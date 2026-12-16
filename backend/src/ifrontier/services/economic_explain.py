"""Deterministic, read-only economic explanations (设计 14 §2/§3/§7/§8).

This module is deliberately *read-only*: every function only issues SELECTs
against the existing SQLite tables (accounts, positions, ledger_entries,
contracts, events, rights, right_events, game_meta).  It never calls
``ContractService``/``ledger``/``rights`` write helpers, never advances the
game clock, never sends messages and never contacts a model.  In particular it
does not call ``rights.get_credential`` because that helper persists lazy
expiry and would turn a read into a write.

The unit of authority is the caller-supplied observer (private view) or the
public view.  Unauthorised callers receive the same generic denial regardless
of whether the target exists.  Public history only exposes explicitly public
entries and never leaks internal identifiers.

Evidence policy (设计 14 §2):
* Historical variable reads (cash/pos/price) were never written to the rule
  execution event.  They are reported as ``unknown`` and are *never* filled
  from the current account state.
* Where the execution path itself proves an amount (full fill, default
  shortfall payload, or uniform default scaling), that proof is used and
  labelled as such.
* Contract titles and memos are recorded claims, not economic evidence.  They
  are returned separately and never influence amounts, control or conclusions.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from ifrontier.infra.sqlite import rights as rights_db
from ifrontier.infra.sqlite.contracts import get_contract as get_contract_record
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.infra.sqlite.ledger import get_snapshot
from ifrontier.services.game_time import economic_now, parse_time_utc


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


def _row_party_tokens(row: Any) -> set:
    tokens: set = set()
    if row is None:
        return tokens
    for value in (
        list(getattr(row, "parties", None) or [])
        + list(getattr(row, "required_signers", None) or [])
        + list(getattr(row, "invited_parties", None) or [])
        + list(getattr(row, "signed_parties", None) or [])
        + [getattr(row, "creator_id", None)]
    ):
        norm = _norm(value)
        if norm:
            tokens.add(norm)
    return tokens


def _contract_authorised(
    observer: Any,
    row: Any,
    events: Sequence[Dict[str, Any]],
) -> bool:
    obs = _norm(observer)
    if not obs:
        return False
    tokens = _row_party_tokens(row)
    for event in events:
        payload = event.get("payload") or {}
        ltype = event.get("logical_type")
        if ltype == _CREATED_EVENT:
            for key in ("parties", "required_signers"):
                values = payload.get(key)
                if isinstance(values, list):
                    for value in values:
                        norm = _norm(value)
                        if norm:
                            tokens.add(norm)
        if ltype in {"contract.signed", "contract.joined", "contract.activated", "contract.terminated"}:
            for key in ("signer", "joiner", "actor_id", "terminated_by"):
                norm = _norm(payload.get(key))
                if norm:
                    tokens.add(norm)
            actor = _norm(_event_actor_id(event))
            if actor and not actor.startswith("system:"):
                tokens.add(actor)
        if ltype == "contract.invited":
            for key in ("invitee", "invited_by"):
                norm = _norm(payload.get(key))
                if norm:
                    tokens.add(norm)
        if ltype == "contract.proposal_created":
            norm = _norm(payload.get("proposer"))
            if norm:
                tokens.add(norm)
        if ltype == "contract.proposal_approved":
            norm = _norm(payload.get("approver"))
            if norm:
                tokens.add(norm)
    return obs in tokens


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


def _parse_terms_row(row: Any) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if row is None:
        return None, "contract_row_missing"
    raw = getattr(row, "terms_json", None)
    if raw is None:
        return None, "terms_json_missing"
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None, "terms_json_invalid"
    if not isinstance(parsed, dict):
        return None, "terms_json_not_object"
    return parsed, None


def _rule_by_id(terms: Optional[Dict[str, Any]], rule_id: Optional[str]) -> Optional[Dict[str, Any]]:
    if not isinstance(terms, dict) or rule_id is None:
        return None
    rules = terms.get("rules")
    if not isinstance(rules, list):
        return None
    for rule in rules:
        if isinstance(rule, dict) and str(rule.get("rule_id") or "") == str(rule_id):
            return rule
    return None


def _terms_without_memo(terms: Any) -> Any:
    """Operative clause view: memo text is a recorded claim, exposed separately."""

    if isinstance(terms, dict):
        return {key: value for key, value in terms.items() if key != "memo"}
    return terms


def _build_terms_timeline(
    contract_id: str,
    row: Any,
    events: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    """Reconstruct the clause history we can *prove* from stored events.

    There is no native contract version column.  CONTRACT_CREATED carries the
    initial terms (written in the same transaction as the row).  Approved
    AMEND proposals carry terms in CONTRACT_PROPOSAL_CREATED and become
    effective at the final approval event.  Direct ``update_contract_terms``
    calls emit no event at all, so a current row that differs from the last
    logged snapshot is flagged as an unlogged change with unknown timing.
    """

    current_terms, current_error = _parse_terms_row(row)
    created_events = [e for e in events if e.get("logical_type") == _CREATED_EVENT]
    snapshots: List[Dict[str, Any]] = []
    notes: List[str] = []
    pending_amendments: List[Dict[str, Any]] = []
    proposals: Dict[str, Dict[str, Any]] = {}
    approvals: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for event in events:
        ltype = event.get("logical_type")
        payload = event.get("payload") or {}
        if ltype == "contract.proposal_created":
            pid = str(payload.get("proposal_id") or "")
            if pid:
                proposals[pid] = event
        elif ltype == "contract.proposal_approved":
            pid = str(payload.get("proposal_id") or "")
            if pid:
                approvals[pid].append(event)

    parties: List[str] = []
    created = created_events[0] if created_events else None
    if created is not None:
        payload = created.get("payload") or {}
        parties = [_norm(p) for p in (payload.get("parties") or []) if _norm(p)]
        terms = payload.get("terms")
        if isinstance(terms, dict):
            snapshots.append(
                {
                    "version": "derived:1",
                    "terms": terms,
                    "effective_at": _event_occurred_iso(created),
                    "effective_order": created.get("commit_order"),
                    "source_event_id": created.get("event_id"),
                    "source": "contract.created",
                    "note": "初始条款快照（与创建同事务写入）。",
                }
            )
        else:
            notes.append("CONTRACT_CREATED 事件缺少可解析的 terms 对象。")
    if not parties and row is not None:
        parties = [_norm(p) for p in (getattr(row, "parties", None) or []) if _norm(p)]

    for pid, proposal_event in proposals.items():
        payload = proposal_event.get("payload") or {}
        if str(payload.get("proposal_type") or "").upper() != "AMEND":
            continue
        details = payload.get("details")
        details = details if isinstance(details, dict) else {}
        new_terms = details.get("terms")
        approval_events = sorted(
            approvals.get(pid, []),
            key=lambda e: (e.get("commit_order") if e.get("commit_order") is not None else 0),
        )
        approvers = {
            _norm((e.get("payload") or {}).get("approver") or _event_actor_id(e))
            for e in approval_events
        }
        all_approved = bool(parties) and set(parties).issubset(approvers)
        if not isinstance(new_terms, dict):
            if all_approved:
                notes.append(
                    f"修正案 {pid} 已获通过但未携带 terms 快照；当前条款可能由未被记录的内容改动。"
                )
            continue
        if all_approved and approval_events:
            last = approval_events[-1]
            snapshots.append(
                {
                    "version": "",
                    "terms": new_terms,
                    "effective_at": _event_occurred_iso(last),
                    "effective_order": last.get("commit_order"),
                    "source_event_id": proposal_event.get("event_id"),
                    "approval_event_id": last.get("event_id"),
                    "source": "contract.proposal_created+approved",
                    "note": "修正案在最后一次批准事件时生效。",
                }
            )
        else:
            pending_amendments.append(
                {
                    "proposal_id": pid,
                    "proposal_event_id": proposal_event.get("event_id"),
                    "approvers": sorted(a for a in approvers if a),
                    "parties": parties,
                    "note": "修正案未获全体当事人批准；未作为生效版本。",
                }
            )

    snapshots.sort(
        key=lambda s: (s.get("effective_order") if s.get("effective_order") is not None else -1)
    )
    for index, snapshot in enumerate(snapshots, start=1):
        snapshot["version"] = f"derived:{index}"
        snapshot["terms_sha"] = _canonical(snapshot.get("terms"))

    status = "proven"
    unlogged = False
    if row is None:
        status = "row_missing"
        unlogged = False
        notes.append("合约行缺失；版本只能依事件快照，无法与当前行核对。")
    elif not snapshots:
        status = "no_created_snapshot"
        notes.append("没有可证明的初始条款快照；不能确认历史执行使用了哪一版条款。")
    elif current_error is not None:
        status = "degraded_current_terms"
        notes.append(f"当前合约行条款不可用（{current_error}）；历史版本只能依事件快照。")
    elif _canonical(current_terms) != _canonical(snapshots[-1]["terms"]):
        status = "unlogged_change"
        unlogged = True
        notes.append(
            "当前合约条款与最后一个有事件记录的版本不一致：存在未留事件的条款修改"
            "（update_contract_terms 不写事件，或其后又被直接改写），生效时间不可证明。"
        )
    else:
        notes.append(
            "当前条款与最后一个有事件记录的版本一致；但若旧档曾直接改写后又改回原样，"
            "本方法无法检测这种净变化为零的修改。"
        )

    return {
        "status": status,
        "snapshots": snapshots,
        "current_terms": current_terms,
        "current_terms_error": current_error,
        "current_row_present": row is not None,
        "unlogged_change_detected": unlogged,
        "pending_amendments": pending_amendments,
        "notes": notes,
    }


def _select_terms_for_execution(
    timeline: Dict[str, Any],
    target_event: Dict[str, Any],
) -> Dict[str, Any]:
    """Pick the clause snapshot applicable when ``target_event`` executed."""

    order = target_event.get("commit_order")
    snapshots = timeline.get("snapshots") or []
    status = timeline.get("status")
    if status == "proven":
        eligible = [
            s
            for s in snapshots
            if s.get("effective_order") is not None
            and order is not None
            and int(s["effective_order"]) < int(order)
        ]
        if not eligible:
            return {
                "status": "missing",
                "snapshot": None,
                "version": None,
                "source": None,
                "candidates": [],
                "notes": ["目标执行之前没有可证明生效的条款版本。"],
            }
        chosen = eligible[-1]
        return {
            "status": "proven",
            "snapshot": chosen,
            "terms": chosen.get("terms"),
            "version": chosen.get("version"),
            "source": {
                "event_id": chosen.get("source_event_id"),
                "event_type": "contract.created"
                if chosen.get("source") == "contract.created"
                else "contract.proposal_approved",
                "effective_at": chosen.get("effective_at"),
                "note": "版本标签为本模块按事件顺序派生的 derived:N；数据库没有原生版本列。",
            },
            "candidates": [],
            "notes": ["按事件提交顺序（rowid）选择目标执行之前最后生效的条款快照。"],
        }

    # Anything else: the version in force at the execution is not provable.
    candidates: List[Dict[str, Any]] = []
    if status == "unlogged_change":
        eligible = [
            s
            for s in snapshots
            if s.get("effective_order") is not None
            and order is not None
            and int(s["effective_order"]) < int(order)
        ]
        if eligible:
            candidates.append(
                {
                    "version": eligible[-1]["version"],
                    "source": "last_logged_snapshot_before_target",
                    "terms": eligible[-1]["terms"],
                }
            )
        if timeline.get("current_terms") is not None:
            candidates.append(
                {
                    "version": "current_row",
                    "source": "current_contract_row",
                    "terms": timeline["current_terms"],
                }
            )
        note = "存在未留事件的条款修改，无法证明目标执行时使用的是哪一版；金额只依执行路径。"
    elif status == "row_missing":
        eligible = [
            s
            for s in snapshots
            if s.get("effective_order") is not None
            and order is not None
            and int(s["effective_order"]) < int(order)
        ]
        if eligible:
            candidates.append(
                {
                    "version": eligible[-1]["version"],
                    "source": "event_snapshot_only_row_missing",
                    "terms": eligible[-1]["terms"],
                }
            )
        note = "合约行缺失；只有事件快照，无法核对是否存在未记录修改。"
    elif status == "no_created_snapshot":
        if timeline.get("current_terms") is not None:
            candidates.append(
                {
                    "version": "current_row",
                    "source": "current_contract_row_no_created_event",
                    "terms": timeline["current_terms"],
                }
            )
        note = "缺少 CONTRACT_CREATED 条款快照；无法证明目标执行时的条款版本。"
    else:
        note = "当前条款行不可用或缺失；无法证明目标执行时的条款版本。"
    return {
        "status": "ambiguous",
        "snapshot": None,
        "terms": None,
        "version": None,
        "source": None,
        "candidates": candidates,
        "notes": [note],
    }


def _select_terms_for_time(
    timeline: Dict[str, Any],
    *,
    as_of: Any,
    visible_events: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    """Terms snapshot available at a knowledge cutoff / now (for pending rules)."""

    status = timeline.get("status")
    snapshots = timeline.get("snapshots") or []
    if status == "proven":
        if as_of is None:
            eligible = list(snapshots)
        else:
            as_of_dt = _parse_dt(as_of)
            max_order = max(
                (e.get("commit_order") for e in visible_events if e.get("commit_order") is not None),
                default=None,
            )
            eligible = [
                s
                for s in snapshots
                if s.get("effective_order") is not None
                and max_order is not None
                and int(s["effective_order"]) <= int(max_order)
            ]
            # Events with equal occurred_at are all visible at the cutoff; use
            # committed order only to break ties.  A snapshot approved at the
            # same economic time is considered effective for "state at cutoff".
            if as_of_dt is not None:
                eligible = [
                    s
                    for s in snapshots
                    if s.get("effective_at") is not None
                    and _parse_dt(s.get("effective_at")) is not None
                    and _parse_dt(s.get("effective_at")) <= as_of_dt
                ] or eligible
        if not eligible:
            return {
                "status": "missing",
                "snapshot": None,
                "terms": None,
                "version": None,
                "candidates": [],
                "notes": ["截止点前没有可用的条款快照。"],
            }
        chosen = eligible[-1]
        return {
            "status": "proven",
            "snapshot": chosen,
            "terms": chosen.get("terms"),
            "version": chosen.get("version"),
            "source": {"event_id": chosen.get("source_event_id"), "effective_at": chosen.get("effective_at")},
            "candidates": [],
            "notes": ["按可见事件选择截止点前最后生效的条款快照。"],
        }

    candidates: List[Dict[str, Any]] = []
    if timeline.get("current_terms") is not None and as_of is None:
        candidates.append(
            {"version": "current_row", "source": "current_contract_row", "terms": timeline["current_terms"]}
        )
    return {
        "status": "ambiguous",
        "snapshot": None,
        "terms": None,
        "version": None,
        "source": None,
        "candidates": candidates,
        "notes": ["条款版本不可证明；待执行规则的表述只能按候选版本参考，不用于断言金额或条件。"],
    }


# ---------------------------------------------------------------------------
# Static value / condition analysis (never resolves current state)
# ---------------------------------------------------------------------------


def _static_value(value: Any) -> Tuple[Optional[float], Optional[List[str]]]:
    """Evaluate a value expression only if it is independent of live state.

    Returns ``(value, refs)``: ``refs is None`` means malformed/unsupported,
    ``refs == []`` means statically known, non-empty refs means it depends on
    runtime variables (so we refuse to evaluate it).
    """

    if isinstance(value, bool):
        return None, None
    if isinstance(value, (int, float)):
        number = _finite(value)
        return (number, []) if number is not None else (None, None)
    if isinstance(value, dict):
        if "var" in value:
            return None, [str(value["var"])]
        if value.get("op") == "var":
            args = value.get("args")
            if isinstance(args, str):
                return None, [args]
            if isinstance(args, list) and len(args) == 1 and isinstance(args[0], str):
                return None, [args[0]]
            if isinstance(args, dict) and "var" in args:
                return None, [str(args["var"])]
            return None, None
        op = value.get("op")
        if op in {"add", "sub", "mul", "div", "min", "max"}:
            args = value.get("args")
            if not isinstance(args, list) or not args:
                return None, None
            values: List[Optional[float]] = []
            all_refs: List[str] = []
            for arg in args:
                val, refs = _static_value(arg)
                if refs is None:
                    return None, None
                all_refs.extend(refs)
                values.append(val)
            if all_refs:
                return None, all_refs
            if any(val is None for val in values):
                return None, []
            try:
                if op == "add":
                    result = float(sum(values))  # type: ignore[arg-type]
                elif op == "sub":
                    if len(values) != 2:
                        return None, []
                    result = float(values[0] - values[1])  # type: ignore[operator]
                elif op == "mul":
                    result = 1.0
                    for item in values:
                        result *= float(item)
                elif op == "div":
                    if len(values) != 2 or values[1] == 0:
                        return None, []
                    result = float(values[0] / values[1])  # type: ignore[operator]
                elif op == "min":
                    result = float(min(values))  # type: ignore[type-var]
                else:
                    result = float(max(values))  # type: ignore[type-var]
            except (TypeError, ValueError, OverflowError):
                return None, []
            return (result, []) if math.isfinite(result) else (None, [])
        return None, None
    return None, None


def _static_compare(op: str, left: Any, right: Any) -> Optional[bool]:
    try:
        if op == "==":
            return left == right
        if op == "!=":
            return left != right
        if op == ">":
            return left > right
        if op == ">=":
            return left >= right
        if op == "<":
            return left < right
        if op == "<=":
            return left <= right
    except TypeError:
        return None
    return None


def _operand_view(opnd: Any, known_values: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[str]]:
    if isinstance(opnd, dict) and "var" in opnd:
        ref = str(opnd["var"])
        view: Dict[str, Any] = {"ref": ref}
        if ref in known_values:
            view["value"] = known_values[ref]
            view["value_status"] = "proven"
        else:
            view["value_status"] = "unknown"
        return view, ref
    if isinstance(opnd, dict) and opnd.get("op") == "var":
        args = opnd.get("args")
        ref = None
        if isinstance(args, str):
            ref = args
        elif isinstance(args, list) and len(args) == 1 and isinstance(args[0], str):
            ref = args[0]
        elif isinstance(args, dict) and "var" in args:
            ref = str(args["var"])
        if ref is not None:
            view = {"ref": ref}
            if ref in known_values:
                view["value"] = known_values[ref]
                view["value_status"] = "proven"
            else:
                view["value_status"] = "unknown"
            return view, ref
    value, refs = _static_value(opnd)
    if refs:
        return {"expression": opnd, "refs": list(refs), "value_status": "unknown"}, None
    if refs == [] and value is not None:
        return {"value": value, "value_status": "known"}, None
    return {"expression": opnd, "value_status": "unknown"}, None


def _constraint_allowed(ref: str) -> bool:
    return (
        ref.startswith("cash:")
        or ref.startswith("pos:")
        or ref.startswith("price:")
        or ref.startswith("contract.runs:")
    )


def _analyze_condition(
    expr: Any,
    result: Optional[bool],
    known_values: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    known = dict(known_values or {})
    refs: List[str] = []
    comparisons: List[Dict[str, Any]] = []
    constraints: List[Dict[str, Any]] = []
    conflicts: List[Dict[str, Any]] = []
    notes: List[str] = []
    status_compare_seen = False

    def walk(node: Any, truth: Optional[bool]) -> None:
        nonlocal status_compare_seen
        if isinstance(node, bool):
            return
        if not isinstance(node, dict):
            return
        op = node.get("op")
        if op in {"and", "or"}:
            args = node.get("args")
            if isinstance(args, list):
                child_truth: Optional[bool] = None
                if op == "and" and truth is True:
                    child_truth = True
                elif op == "or" and truth is False:
                    child_truth = False
                for arg in args:
                    walk(arg, child_truth)
            return
        if op == "not":
            child_truth = None if truth is None else not truth
            walk(node.get("arg"), child_truth)
            return
        if op in _COMPARE_OPS:
            left_view, left_ref = _operand_view(node.get("left"), known)
            right_view, right_ref = _operand_view(node.get("right"), known)
            if left_ref is not None:
                refs.append(left_ref)
            if right_ref is not None:
                refs.append(right_ref)
            for view in (left_view, right_view):
                for ref in view.get("refs", []) or []:
                    refs.append(ref)
                if "ref" in view:
                    status_compare_seen = status_compare_seen or str(view["ref"]).startswith("contract.status:")
            static_result: Optional[bool] = None
            if "value" in left_view and "value" in right_view:
                static_result = _static_compare(op, left_view["value"], right_view["value"])
            node_truth = truth if truth is not None else static_result
            if (
                truth is not None
                and static_result is not None
                and static_result != truth
            ):
                conflicts.append(
                    {
                        "code": "condition_result_conflicts_with_static_operands",
                        "op": op,
                        "left": left_view,
                        "right": right_view,
                        "event_result": truth,
                        "static_result": static_result,
                    }
                )
                node_truth = truth
            comparisons.append(
                {
                    "op": op,
                    "left": left_view,
                    "right": right_view,
                    "result": node_truth,
                }
            )
            if node_truth is not None:
                if left_ref and _constraint_allowed(left_ref) and "value" in right_view:
                    constraints.append(
                        {
                            "ref": left_ref,
                            "op": op,
                            "value": right_view["value"],
                            "unit": _unit_for("CASH") if left_ref.startswith("cash:") else None,
                            "derived_from": f"condition_result={str(node_truth).lower()}",
                        }
                    )
                elif right_ref and _constraint_allowed(right_ref) and "value" in left_view:
                    constraints.append(
                        {
                            "ref": right_ref,
                            "op": _FLIP_OP.get(op, op),
                            "value": left_view["value"],
                            "unit": _unit_for("CASH") if right_ref.startswith("cash:") else None,
                            "derived_from": f"condition_result={str(node_truth).lower()}",
                        }
                    )
            return
        # Unknown condition node: still collect refs from a value expression.
        _, refs_found = _static_value(node)
        if refs_found:
            refs.extend(refs_found)

    walk(expr, result)
    refs = sorted(set(refs))
    # Known exact reads make derived inequalities redundant.
    constraints = [c for c in constraints if c["ref"] not in known]
    if status_compare_seen:
        notes.append(
            "引擎在比较前会把 contract.status 的 'SIGNED' 归一化为 'ACTIVE'（仅 ==/!=）；"
            "本解释报告原始读数并按实际比较结果列出约束。"
        )
    return {
        "expression": expr,
        "result": result,
        "read_refs": refs,
        "comparisons": comparisons,
        "read_constraints": constraints,
        "consistency": "conflict" if conflicts else "ok",
        "conflicts": conflicts,
        "notes": notes,
    }


# ---------------------------------------------------------------------------
# Condition read resolution (the provable subset)
# ---------------------------------------------------------------------------


def _contract_status_at(
    contract_id: str,
    before_order: Optional[int],
    all_events: Sequence[Dict[str, Any]],
) -> Tuple[Optional[str], str]:
    events = [
        event
        for event in all_events
        if str(event.get("contract_id") or "") == str(contract_id)
        and (
            before_order is None
            or event.get("commit_order") is None
            or int(event["commit_order"]) < int(before_order)
        )
    ]
    events.sort(key=lambda e: e.get("commit_order") if e.get("commit_order") is not None else 0)
    if not events:
        return None, "no_contract_events_before_target"
    created = next((e for e in events if e.get("logical_type") == _CREATED_EVENT), None)
    if created is None:
        # Without a creation event we cannot prove the starting state.
        return None, "no_contract_created_event"
    payload = created.get("payload") or {}
    required = {
        _norm(x)
        for x in (payload.get("required_signers") or [])
        if _norm(x)
    }
    signed: set = set()
    status = "DRAFT"
    for event in events:
        ltype = event.get("logical_type")
        pl = event.get("payload") or {}
        if ltype == _SIGNED_EVENT:
            signer = _norm(pl.get("signer") or _event_actor_id(event))
            if signer:
                signed.add(signer)
            if required and required.issubset(signed):
                status = "SIGNED"
        elif ltype == _ACTIVATED_EVENT:
            status = "ACTIVE"
        elif ltype == _SETTLED_EVENT:
            status = "SETTLED"
        elif ltype == _DEFAULTED_EVENT:
            status = "DEFAULTED"
        elif ltype == "contract.terminated":
            status = "TERMINATED"
    return status, "reconstructed_from_contract_events_before_commit_order"


def _resolve_condition_reads(
    refs: Sequence[str],
    *,
    contract_id: str,
    target_event: Dict[str, Any],
    all_events_loader,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]], List[str]]:
    known: Dict[str, Any] = {}
    readings: List[Dict[str, Any]] = []
    unresolved: List[Dict[str, Any]] = []
    notes: List[str] = []
    all_events: Optional[List[Dict[str, Any]]] = None

    def get_all() -> List[Dict[str, Any]]:
        nonlocal all_events
        if all_events is None:
            all_events = list(all_events_loader() or [])
        return all_events

    for ref in refs:
        raw = str(ref)
        if raw.startswith("contract.status:"):
            rest = raw.split(":", 1)[1]
            cid = rest.split(":", 1)[0]
            if cid == contract_id:
                known[raw] = "ACTIVE"
                readings.append(
                    {
                        "ref": raw,
                        "value": "ACTIVE",
                        "value_status": "proven",
                        "basis": "run_rules/settle precondition requires the contract to be ACTIVE during evaluation; own status is not changed mid-rule.",
                    }
                )
            else:
                value, basis = _contract_status_at(cid, target_event.get("commit_order"), get_all())
                if value is not None:
                    known[raw] = value
                    readings.append(
                        {"ref": raw, "value": value, "value_status": "proven", "basis": basis}
                    )
                else:
                    entry = {
                        "ref": raw,
                        "value": None,
                        "value_status": "unknown",
                        "reason": "无法从事件重建目标合约在读取时的状态。",
                        "basis": basis,
                    }
                    readings.append(entry)
                    unresolved.append({"code": "condition_read_unknown", "ref": raw, "reason": entry["reason"]})
            continue
        if raw.startswith("contract.runs:"):
            rest = raw[len("contract.runs:") :]
            if ":" in rest:
                cid, rule_id = rest.split(":", 1)
                events = [
                    event
                    for event in get_all()
                    if event.get("logical_type") == _RULE_EVENT
                    and str(event.get("contract_id") or "") == str(cid)
                    and str((event.get("payload") or {}).get("rule_id") or "") == str(rule_id)
                    and event.get("commit_order") is not None
                    and target_event.get("commit_order") is not None
                    and int(event["commit_order"]) < int(target_event["commit_order"])
                    and (event.get("payload") or {}).get("executed") is True
                ]
                value = float(len(events))
                known[raw] = value
                readings.append(
                    {
                        "ref": raw,
                        "value": value,
                        "value_status": "proven",
                        "basis": "count of executed contract.rule_executed events before the target commit order; direct rule_state writes (if any) are not reflected.",
                    }
                )
            else:
                readings.append(
                    {"ref": raw, "value": None, "value_status": "unknown", "reason": "contract.runs 变量格式无效。"}
                )
                unresolved.append({"code": "condition_read_unknown", "ref": raw, "reason": "contract.runs 变量格式无效。"})
            continue
        if raw.startswith("cash:") or raw.startswith("pos:") or raw.startswith("price:"):
            entry = {
                "ref": raw,
                "value": None,
                "value_status": "unknown",
                "reason": "规则执行事件未记录该变量读值；不得用当前余额/持仓/价格回填历史。",
            }
            readings.append(entry)
            unresolved.append({"code": "condition_read_unknown", "ref": raw, "reason": entry["reason"]})
            continue
        entry = {
            "ref": raw,
            "value": None,
            "value_status": "unknown",
            "reason": "未知或未记录的变量来源。",
        }
        readings.append(entry)
        unresolved.append({"code": "condition_read_unknown", "ref": raw, "reason": entry["reason"]})

    if unresolved:
        notes.append(
            "历史变量读值没有落库；只有可由事件结果反推的不等式约束被列出，"
            "其余读数保持 unknown。"
        )
    return known, readings, unresolved, notes


# ---------------------------------------------------------------------------
# Transfers / actual ledger legs / formula
# ---------------------------------------------------------------------------


def _extract_transfer_specs(container: Any) -> List[Dict[str, Any]]:
    raw: Any = None
    if isinstance(container, dict):
        if "actions" in container and isinstance(container.get("actions"), dict):
            raw = container["actions"].get("transfers")
        elif "transfers" in container:
            raw = container.get("transfers")
    if not isinstance(raw, list):
        return []
    specs: List[Dict[str, Any]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            specs.append(
                {
                    "index": index,
                    "valid": False,
                    "from": None,
                    "to": None,
                    "asset_type": None,
                    "symbol": None,
                    "quantity_kind": "invalid",
                    "quantity": None,
                    "expression": None,
                    "refs": None,
                }
            )
            continue
        q_raw = item.get("quantity")
        static_value: Optional[float] = None
        refs: Optional[List[str]] = None
        expression: Any = None
        kind = "invalid"
        if isinstance(q_raw, dict) and "expr" in q_raw:
            expression = q_raw.get("expr")
            static_value, refs = _static_value(expression)
            if static_value is not None and refs == []:
                kind = "static_expression"
            elif refs:
                kind = "expression"
            else:
                kind = "invalid_expression"
        elif isinstance(q_raw, (int, float)) and not isinstance(q_raw, bool):
            static_value = _finite(q_raw)
            kind = "literal" if static_value is not None else "invalid"
        else:
            kind = "invalid"
        specs.append(
            {
                "index": index,
                "valid": kind != "invalid" and kind != "invalid_expression",
                "from": _norm(item.get("from")) or None,
                "to": _norm(item.get("to")) or None,
                "asset_type": str(item.get("asset_type") or "").upper() or None,
                "symbol": str(item.get("symbol")) if item.get("symbol") is not None else None,
                "quantity_kind": kind,
                "quantity": static_value,
                "expression": expression,
                "refs": refs,
            }
        )
    return specs


def _ledger_legs(entries: Sequence[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Pair negative/positive ledger entries into transfer legs, preserving duplicates."""

    grouped: Dict[Tuple[str, str, float], Dict[str, List[Dict[str, Any]]]] = {}
    for entry in entries:
        delta = entry.get("delta")
        if delta is None or abs(delta) <= _EPS:
            continue
        key = (str(entry["asset_type"]), str(entry["symbol"]), abs(float(delta)))
        bucket = grouped.setdefault(key, {"neg": [], "pos": []})
        if delta < 0:
            bucket["neg"].append(entry)
        else:
            bucket["pos"].append(entry)
    legs: List[Dict[str, Any]] = []
    unpaired: List[Dict[str, Any]] = []
    for (asset_type, symbol, qty), bucket in grouped.items():
        negs = sorted(bucket["neg"], key=lambda e: e["ledger_order"])
        poss = sorted(bucket["pos"], key=lambda e: e["ledger_order"])
        pair_count = min(len(negs), len(poss))
        for idx in range(pair_count):
            neg = negs[idx]
            pos = poss[idx]
            legs.append(
                {
                    "from": neg["account_id"],
                    "to": pos["account_id"],
                    "asset_type": asset_type,
                    "symbol": symbol,
                    "quantity": float(qty),
                    "unit": _unit_for(asset_type),
                    "ledger_entry_ids": [neg["entry_id"], pos["entry_id"]],
                    "from_entry_id": neg["entry_id"],
                    "to_entry_id": pos["entry_id"],
                    "from_ledger_order": neg["ledger_order"],
                    "to_ledger_order": pos["ledger_order"],
                    "recorded_at": neg.get("recorded_at"),
                }
            )
        for entry in negs[pair_count:]:
            unpaired.append(
                {
                    "entry_id": entry["entry_id"],
                    "account_id": entry["account_id"],
                    "delta": entry["delta"],
                    "reason": "no matching receiving leg with the same asset/symbol/quantity",
                }
            )
        for entry in poss[pair_count:]:
            unpaired.append(
                {
                    "entry_id": entry["entry_id"],
                    "account_id": entry["account_id"],
                    "delta": entry["delta"],
                    "reason": "no matching paying leg with the same asset/symbol/quantity",
                }
            )
    legs.sort(key=lambda leg: (leg["from_ledger_order"], leg["to_ledger_order"]))
    unpaired.sort(key=lambda item: item["entry_id"])
    return legs, unpaired


def _actual_legs_summary(legs: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    cash_arrived: Dict[str, float] = defaultdict(float)
    cash_paid: Dict[str, float] = defaultdict(float)
    by_asset: Dict[str, float] = defaultdict(float)
    for leg in legs:
        asset = leg["asset_type"]
        by_asset[asset] += float(leg["quantity"])
        if asset == "CASH":
            cash_arrived[leg["to"]] += float(leg["quantity"])
            cash_paid[leg["from"]] += float(leg["quantity"])
    return {
        "cash_arrived_by": {k: v for k, v in sorted(cash_arrived.items())},
        "cash_paid_by": {k: v for k, v in sorted(cash_paid.items())},
        "by_asset_type": {k: v for k, v in sorted(by_asset.items())},
    }


def _ledger_entries_view(entries: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [
        {
            "entry_id": entry["entry_id"],
            "account_id": entry["account_id"],
            "asset_type": entry["asset_type"],
            "symbol": entry["symbol"],
            "delta": entry["delta"],
            "unit": _unit_for(entry["asset_type"]),
            "event_id": entry["event_id"],
            "ledger_order": entry["ledger_order"],
            "recorded_at": entry.get("recorded_at"),
        }
        for entry in entries
    ]


def _shortfall_groups(defaulted_event: Optional[Dict[str, Any]]) -> Tuple[Optional[Dict[Tuple[str, str, str], float]], Optional[float]]:
    """Return (formula shortfall by (from, asset, symbol), fill_ratio)."""

    if defaulted_event is None:
        return None, None
    payload = defaulted_event.get("payload") or {}
    fill = _finite(payload.get("fill_ratio"))
    raw = payload.get("shortfall_by_from")
    groups: Dict[Tuple[str, str, str], float] = {}
    if isinstance(raw, dict):
        for from_id, items in raw.items():
            if not isinstance(items, dict):
                continue
            for key, value in items.items():
                amount = _finite(value)
                if amount is None:
                    continue
                key_text = str(key)
                if ":" not in key_text:
                    continue
                asset, symbol = key_text.split(":", 1)
                groups[(_norm(from_id), asset.upper(), symbol)] = amount
    return groups, fill


def _group_label(group: Tuple[str, str, str]) -> str:
    return f"{group[0]} / {group[1]} {group[2]}"


def _compute_formula(
    specs: Sequence[Dict[str, Any]],
    *,
    actual_legs: Sequence[Dict[str, Any]],
    actual_entries: Sequence[Dict[str, Any]],
    executed: bool,
    defaulted_event: Optional[Dict[str, Any]],
    settlement_event_id: Optional[str],
    fill_ratio: Optional[float],
    fill_ratio_source: Optional[str],
) -> Dict[str, Any]:
    """Recover formula obligations from execution evidence only.

    * full fill: amounts equal the actually paid legs (a positive formula leg
      cannot disappear without a default);
    * defaulted: ``shortfall_by_from`` is the engine's own record of
      ``required - required * fill_ratio``, so ``required`` is recoverable;
    * the scaling is uniform (``quantity * fill_ratio``), so a paid leg with
      ``fill_ratio > 0`` also implies ``formula = paid / fill_ratio``.

    The exact historical *variable read value* remains unknown; these
    identities only recover the resulting amount.
    """

    notes: List[str] = []
    spec_groups: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = defaultdict(list)
    for spec in specs:
        if spec.get("from") and spec.get("asset_type") and spec.get("symbol") is not None:
            spec_groups[(spec["from"], spec["asset_type"], spec["symbol"])].append(spec)
    actual_groups: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = defaultdict(list)
    for leg in actual_legs:
        actual_groups[(leg["from"], leg["asset_type"], leg["symbol"])].append(leg)
    actual_totals = {group: sum(float(l["quantity"]) for l in legs) for group, legs in actual_groups.items()}

    all_groups = sorted(set(spec_groups) | set(actual_groups))
    shortfall_groups, _default_fill = _shortfall_groups(defaulted_event)

    if not executed:
        return {
            "status": "not_incurred",
            "source": "rule_not_executed",
            "cash_total": None,
            "by_asset": {},
            "by_group": [],
            "legs": [],
            "shortfall_vs_actual": None,
            "shortfall_source": None,
            "fill_ratio": fill_ratio,
            "fill_ratio_source": fill_ratio_source,
            "notes": ["规则未执行，公式义务未发生；不把条款金额当作已成立应付。"],
        }

    group_results: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    conflict = False
    if fill_ratio is None:
        status = "unknown"
        notes.append("缺少可证明的默认缩放比例（fill_ratio），无法由执行路径恢复公式应付。")
        formula_total_known = False
    elif fill_ratio >= 1.0 - _EPS:
        status = "known"
        if defaulted_event is not None:
            notes.append("事件记录 fill_ratio≈1 且存在违约事件，证据不一致；按执行路径仅能报告实付。")
            status = "conflict"
            conflict = True
        for group in all_groups:
            total = actual_totals.get(group, 0.0)
            if group in actual_groups:
                basis = "full_fill_actual_equals_formula"
            else:
                basis = "full_fill_absent_paid_leg_implies_zero_within_epsilon"
                if group in spec_groups:
                    static_values = [
                        s["quantity"]
                        for s in spec_groups[group]
                        if s.get("quantity_kind") == "literal" or s.get("quantity_kind") == "static_expression"
                    ]
                    if static_values and any(v > _EPS for v in static_values if v is not None):
                        conflict = True
                        status = "conflict"
                        basis = "conflict_full_fill_positive_static_leg_has_no_ledger_entry"
                        notes.append(
                            f"组 {_group_label(group)} 有正的静态应付但账本没有任何实付分录；"
                            "执行事件/账本证据不一致，不能据此断言实付为零。"
                        )
            group_results[group] = {"quantity": total, "basis": basis, "consistent": not conflict}
    else:
        # Defaulted / partial fill: recover required from shortfall_by_from.
        status = "known"
        if shortfall_groups is None:
            status = "unknown"
            notes.append("执行事件没有可解析的 CONTRACT_DEFAULTED.shortfall_by_from；公式应付未知。")
        else:
            if defaulted_event is None:
                status = "unknown"
                notes.append("未找到与此结算对应的 CONTRACT_DEFAULTED 事件。")
            for group in sorted(set(all_groups) | set(shortfall_groups)):
                short = shortfall_groups.get(group)
                actual = actual_totals.get(group, 0.0)
                if fill_ratio <= _EPS:
                    if actual > _EPS:
                        conflict = True
                        status = "conflict"
                        notes.append(
                            f"组 {_group_label(group)} 在 fill_ratio=0 时仍有实付分录；事件与账本不一致。"
                        )
                    required = short if short is not None else 0.0
                    basis = "default_shortfall_by_from_required_equals_shortfall_at_ratio_0"
                else:
                    if short is not None:
                        required = short / (1.0 - fill_ratio)
                        basis = "default_shortfall_by_from_required_shortfall_over_one_minus_fill_ratio"
                        expected_paid = required * fill_ratio
                        if abs(expected_paid - actual) > max(1e-6, abs(expected_paid) * 1e-6):
                            conflict = True
                            status = "conflict"
                            notes.append(
                                f"组 {_group_label(group)} 由缺口反推的应付 {required} 与实付 {actual} 不一致；"
                                "证据冲突。"
                            )
                    elif actual > _EPS:
                        required = actual / fill_ratio
                        basis = "default_paid_over_fill_ratio_shortfall_missing"
                    else:
                        required = 0.0
                        basis = "default_absent_from_shortfall_and_ledger_implies_zero"
                        if group in spec_groups:
                            static_values = [
                                s["quantity"]
                                for s in spec_groups[group]
                                if s.get("quantity_kind") in {"literal", "static_expression"}
                            ]
                            if any(v is not None and v > _EPS for v in static_values):
                                conflict = True
                                status = "conflict"
                                notes.append(
                                    f"组 {_group_label(group)} 有正的静态应付但既无实付也无缺口记录。"
                                )
                group_results[group] = {
                    "quantity": required,
                    "actual": actual,
                    "shortfall_event": short,
                    "basis": basis,
                    "consistent": not conflict,
                }

    # Assign formula quantities to individual legs where provable.
    legs_out: List[Dict[str, Any]] = []
    for group, group_specs in spec_groups.items():
        group_total = group_results.get(group, {}).get("quantity")
        static_sum = 0.0
        for spec in group_specs:
            if spec.get("quantity_kind") in {"literal", "static_expression"} and spec.get("quantity") is not None:
                static_sum += float(spec["quantity"])
        expression_specs = [
            s
            for s in group_specs
            if s.get("quantity_kind") not in {"literal", "static_expression"}
        ]
        remaining = None
        if group_total is not None:
            remaining = float(group_total) - static_sum
        for spec in group_specs:
            static = spec.get("quantity") if spec.get("quantity_kind") in {"literal", "static_expression"} else None
            leg_formula: Optional[float] = None
            leg_status = "unknown"
            leg_basis = None
            if static is not None:
                leg_formula = float(static)
                leg_status = "known_from_terms"
                leg_basis = "literal / state-independent expression in the selected clause snapshot"
                if group_total is not None and len(group_specs) == 1:
                    if abs(float(group_total) - float(static)) > max(1e-6, abs(float(group_total)) * 1e-6):
                        leg_status = "conflict"
                        leg_basis = (
                            f"terms quantity {static} differs from execution-path formula {group_total}"
                        )
                        conflict = True
                        status = "conflict"
                elif group_total is not None and len(group_specs) > 1 and any(
                    s.get("quantity_kind") not in {"literal", "static_expression"} for s in group_specs
                ):
                    # Static leg itself is still known; group total consistency is checked below.
                    pass
            elif group_total is not None:
                if len(expression_specs) == 1 and remaining is not None:
                    if remaining < -max(1e-6, abs(float(group_total)) * 1e-6):
                        leg_status = "conflict"
                        leg_basis = f"group formula total {group_total} minus static legs is negative"
                        conflict = True
                        status = "conflict"
                    else:
                        leg_formula = max(0.0, remaining)
                        leg_status = "derived_from_group_total"
                        leg_basis = (
                            "only expression leg in this (from, asset, symbol) group; "
                            "formula group total is proven by the execution path"
                        )
                else:
                    leg_status = "group_total_only"
                    leg_basis = (
                        "multiple expression legs share this group; only the group total is provable, "
                        "not the split between them"
                    )
            legs_out.append(
                {
                    "index": spec.get("index"),
                    "from": spec.get("from"),
                    "to": spec.get("to"),
                    "asset_type": spec.get("asset_type"),
                    "symbol": spec.get("symbol"),
                    "unit": _unit_for(spec.get("asset_type") or ""),
                    "listed_quantity": static,
                    "listed_quantity_kind": spec.get("quantity_kind"),
                    "formula_quantity": leg_formula,
                    "formula_status": leg_status,
                    "basis": leg_basis,
                    "group": list(group),
                    "group_formula_total": group_total,
                }
            )
        if group_total is not None and expression_specs:
            static_known_sum = static_sum
            for spec in expression_specs:
                if len(expression_specs) == 1:
                    continue
                # We can't split; no sum check beyond static vs total.
            if len(expression_specs) == 1:
                assigned = [leg for leg in legs_out if leg["group"] == list(group)]
                assigned_sum = sum(
                    (leg["formula_quantity"] or 0.0)
                    for leg in assigned
                    if leg["formula_quantity"] is not None
                )
                if abs(assigned_sum - float(group_total)) > max(1e-6, abs(float(group_total)) * 1e-6):
                    conflict = True
                    status = "conflict"
                    notes.append(
                        f"组 {_group_label(group)} 的分腿公式合计 {assigned_sum} 与组应付 {group_total} 不一致。"
                    )
    # Merge groups that only exist in actual legs (e.g. terms ambiguous or spec missing).
    for group in actual_groups:
        if group in spec_groups:
            continue
        group_total = group_results.get(group, {}).get("quantity")
        legs_out.append(
            {
                "index": None,
                "from": group[0],
                "to": None,
                "asset_type": group[1],
                "symbol": group[2],
                "unit": _unit_for(group[1]),
                "listed_quantity": None,
                "listed_quantity_kind": None,
                "formula_quantity": group_total,
                "formula_status": "derived_from_execution_path" if group_total is not None else "unknown",
                "basis": "no clause transfer spec available; group amount comes from execution evidence",
                "group": list(group),
                "group_formula_total": group_total,
            }
        )

    # Aggregate by asset and cash total.
    cash_total: Optional[float] = None
    by_asset: Dict[str, float] = {}
    all_groups_known = bool(group_results) and all(
        item.get("quantity") is not None for item in group_results.values()
    )
    if all_groups_known:
        for group, result in group_results.items():
            key = group[1] if group[1] == "CASH" else f"{group[1]}:{group[2]}"
            by_asset[key] = by_asset.get(key, 0.0) + float(result["quantity"])
        cash_total = sum(
            float(result["quantity"]) for group, result in group_results.items() if group[1] == "CASH"
        )
    if status == "known" and conflict:
        status = "conflict"
    if status == "known" and not all_groups_known:
        status = "partial"

    # Event-reported and computed shortfall.
    shortfall_event = None
    if shortfall_groups is not None:
        shortfall_event = {
            "by_group": [
                {
                    "from": group[0],
                    "asset_type": group[1],
                    "symbol": group[2],
                    "quantity": qty,
                    "unit": _unit_for(group[1]),
                }
                for group, qty in sorted(shortfall_groups.items())
            ],
            "cash_total": sum(q for group, q in shortfall_groups.items() if group[1] == "CASH"),
            "source": "CONTRACT_DEFAULTED.shortfall_by_from",
        }

    shortfall_vs_actual = None
    if all_groups_known:
        diffs = []
        for group, result in sorted(group_results.items()):
            formula_qty = float(result["quantity"])
            actual_qty = actual_totals.get(group, 0.0)
            diff = formula_qty - actual_qty
            if abs(diff) > 1e-6:
                diffs.append(
                    {
                        "from": group[0],
                        "asset_type": group[1],
                        "symbol": group[2],
                        "quantity": diff,
                        "unit": _unit_for(group[1]),
                        "basis": "formula_minus_actual",
                    }
                )
        shortfall_vs_actual = {
            "by_group": diffs,
            "cash_total": sum(d["quantity"] for d in diffs if d["asset_type"] == "CASH"),
            "quantity_total_by_asset": {
                key: sum(d["quantity"] for d in diffs if (d["asset_type"] == "CASH" and key == "CASH") or (f"{d['asset_type']}:{d['symbol']}" == key))
                for key in {d["asset_type"] if d["asset_type"] == "CASH" else f"{d['asset_type']}:{d['symbol']}" for d in diffs}
            },
            "source": "formula_groups_minus_actual_legs",
        }

    # Distinguish full fill from partial/default for the caller.
    if fill_ratio is not None and fill_ratio < 1.0 - _EPS:
        fill_state = "partial_or_default_scaled"
    elif defaulted_event is not None:
        fill_state = "defaulted"
    else:
        fill_state = "full"

    return {
        "status": status,
        "source": "execution_path" if specs else "execution_path_without_terms",
        "fill_state": fill_state,
        "cash_total": cash_total,
        "by_asset": dict(sorted(by_asset.items())) if all_groups_known else {},
        "by_group": [
            {
                "from": group[0],
                "asset_type": group[1],
                "symbol": group[2],
                "quantity": result.get("quantity"),
                "actual": result.get("actual", actual_totals.get(group, 0.0)),
                "shortfall_event": result.get("shortfall_event"),
                "basis": result.get("basis"),
                "consistent": bool(result.get("consistent", True)),
                "unit": _unit_for(group[1]),
            }
            for group, result in sorted(group_results.items())
        ],
        "legs": sorted(
            legs_out,
            key=lambda leg: (leg.get("index") if leg.get("index") is not None else 10**9, leg.get("from") or ""),
        ),
        "shortfall_vs_actual": shortfall_vs_actual,
        "shortfall_event": shortfall_event,
        "fill_ratio": fill_ratio,
        "fill_ratio_source": fill_ratio_source,
        "notes": notes,
    }


# ---------------------------------------------------------------------------
# Rights transfer views
# ---------------------------------------------------------------------------


def _right_transfer_views(
    settlement_event_id: Optional[str],
    right_legs: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    if not settlement_event_id:
        return []
    views: List[Dict[str, Any]] = []
    for leg in right_legs:
        credential_id = leg["symbol"]
        events = _right_events_for_credential(credential_id)
        linked = [
            event
            for event in events
            if str(event.get("event_id") or "").startswith(f"{settlement_event_id}:")
            or str(event.get("event_id") or "") == f"{settlement_event_id}:RIGHT:{credential_id}"
        ]
        for event in linked:
            version_raw = event.get("version")
            version = int(version_raw) if version_raw is not None else None
            prior_events = [
                e
                for e in events
                if e.get("occurred_at") is not None
                and event.get("occurred_at") is not None
                and (
                    str(e.get("occurred_at")) < str(event.get("occurred_at"))
                    or (
                        str(e.get("occurred_at")) == str(event.get("occurred_at"))
                        and int(e.get("version") or 0) < int(event.get("version") or 0)
                    )
                )
            ]
            prior = prior_events[-1] if prior_events else None
            before_holder = event.get("from_holder")
            before_version = (
                int(prior["version"])
                if prior is not None and prior.get("version") is not None
                else (version - 1 if version is not None else None)
            )
            before_status = _right_status_after_event(str(prior.get("event_type"))) if prior else "UNKNOWN"
            after_holder = event.get("to_holder")
            after_status = _right_status_after_event(str(event.get("event_type")))
            views.append(
                {
                    "credential_id": credential_id,
                    "right_event_id": event.get("event_id"),
                    "event_type": event.get("event_type"),
                    "occurred_at": event.get("occurred_at"),
                    "actor_id": event.get("actor_id"),
                    "version": version,
                    "before": {
                        "holder": before_holder,
                        "status": before_status if prior else "ACTIVE_OR_LOCKED_UNSPECIFIED",
                        "version": before_version,
                        "note": "引擎只允许 ACTIVE 或 LOCKED 且未到期的权利被转移；事件不记录二者中的哪一个。"
                        if prior is None
                        else "由同一凭证的前一条 right_event 重建。",
                    },
                    "after": {
                        "holder": after_holder,
                        "status": after_status,
                        "version": version,
                    },
                    "ledger_entry_ids": leg.get("ledger_entry_ids"),
                    "before_after_reconciled": bool(
                        after_holder == leg["to"]
                        and (before_holder is None or _norm(before_holder) == _norm(leg["from"]))
                    ),
                }
            )
    return views


def _right_usage_view(referenced_credentials: Sequence[str], *, at: Any) -> Dict[str, Any]:
    at_dt = _parse_dt(at) if at is not None else economic_now()
    used_events: List[Dict[str, Any]] = []
    other_status_events: List[Dict[str, Any]] = []
    for cid in sorted(set(str(x) for x in referenced_credentials if x)):
        for event in _right_events_for_credential(cid):
            occurred = _parse_dt(event.get("occurred_at"))
            if occurred is not None and at_dt is not None and occurred > at_dt:
                continue
            etype = str(event.get("event_type") or "").upper()
            item = {
                "credential_id": cid,
                "event_type": etype,
                "event_id": event.get("event_id"),
                "occurred_at": event.get("occurred_at"),
                "version": event.get("version"),
                "actor_id": event.get("actor_id"),
            }
            if etype == "USED":
                used_events.append(item)
            elif etype in {"CANCELLED", "EXPIRED", "LOCKED", "LOCK_RELEASED"}:
                other_status_events.append(item)
    return {
        "used_events": used_events,
        "status_events": other_status_events,
        "attributed_to_this_execution": False,
        "note": "权利是否被实际使用（核销）以 USED 事件为准；仅持有或转让不构成使用/履约证据。",
    }


# ---------------------------------------------------------------------------
# Pending rules / control (for contract-level explanations)
# ---------------------------------------------------------------------------


def _rule_schedule_view(rule: Dict[str, Any]) -> Dict[str, Any]:
    schedule = rule.get("schedule")
    if schedule is None:
        schedule = {"type": "once"}
    if not isinstance(schedule, dict):
        return {"type": "invalid", "valid": False, "note": "schedule 不是对象。"}
    stype = str(schedule.get("type") or "once")
    out: Dict[str, Any] = {
        "type": stype,
        "raw": schedule,
        "valid": True,
        "max_runs": schedule.get("max_runs"),
        "interval_seconds": schedule.get("interval_seconds"),
        "first_run": schedule.get("first_run") or ("immediate" if stype == "interval" else None),
    }
    return out


def _effective_trigger_policy(row: Any) -> Dict[str, Any]:
    if row is None:
        return {"available": False, "reason": "contract_record_missing", "policy": None}
    try:
        from ifrontier.services.contracts import ContractService

        policy = ContractService._normalize_trigger_policy_from_record(row)
    except Exception:
        return {"available": False, "reason": "trigger_policy_unreadable", "policy": None}
    return {
        "available": True,
        "policy": policy,
        "source": "current contract trigger_policy (normalized with the same defaults as the engine); historical policy versions are not separately recorded.",
    }


def _run_trigger_view(
    policy_info: Dict[str, Any],
    row: Any,
) -> Dict[str, Any]:
    if not policy_info.get("available"):
        return {
            "available": False,
            "reason": policy_info.get("reason"),
            "actor_scope": None,
            "execution_mode": None,
            "eligible_manual_actors": None,
            "scheduler_can_trigger": None,
            "source": policy_info.get("source"),
        }
    policy = policy_info.get("policy") or {}
    action = policy.get("run_rules") if isinstance(policy, dict) else None
    action = action if isinstance(action, dict) else {}
    scope = str(action.get("actor_scope") or "ANY_PARTY").upper()
    mode = str(action.get("execution_mode") or "MANUAL_OR_SCHEDULED").upper()
    if scope == "SYSTEM_ONLY":
        eligible = []
    elif scope == "CREATOR_ONLY":
        eligible = [_norm(getattr(row, "creator_id", None))] if row is not None and _norm(getattr(row, "creator_id", None)) else []
    else:
        tokens: set = set()
        if row is not None:
            if scope == "ANY_SIGNER":
                tokens.update(_norm(x) for x in (getattr(row, "signed_parties", None) or []))
                tokens.update(_norm(x) for x in (getattr(row, "required_signers", None) or []))
                tokens.add(_norm(getattr(row, "creator_id", None)))
            else:  # ANY_PARTY
                tokens.update(_norm(x) for x in (getattr(row, "parties", None) or []))
                tokens.update(_norm(x) for x in (getattr(row, "invited_parties", None) or []))
                tokens.update(_norm(x) for x in (getattr(row, "required_signers", None) or []))
                tokens.add(_norm(getattr(row, "creator_id", None)))
        eligible = sorted(x for x in tokens if x)
    scheduler_can = scope == "SYSTEM_ONLY" or mode in {"SCHEDULED", "MANUAL_OR_SCHEDULED"}
    manual_can = scope != "SYSTEM_ONLY" and mode in {"MANUAL", "MANUAL_OR_SCHEDULED"}
    return {
        "available": True,
        "actor_scope": scope,
        "execution_mode": mode,
        "eligible_manual_actors": eligible if manual_can else [],
        "scheduler_can_trigger": scheduler_can,
        "manual_trigger_allowed": manual_can,
        "source": policy_info.get("source"),
    }


def _pending_rules(
    *,
    contract_id: str,
    row: Any,
    events: Sequence[Dict[str, Any]],
    all_events_loader,
    terms_selection: Dict[str, Any],
    reference_now: datetime,
    cutoff: Optional[datetime] = None,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    notes: List[str] = []
    terms = terms_selection.get("terms")
    if not isinstance(terms, dict):
        return [], ["条款版本不可证明；无法重建待执行规则的控制权与到期。"]
    rules_raw = terms.get("rules")
    if not isinstance(rules_raw, list):
        run_view = _run_trigger_view(_effective_trigger_policy(row), row)
        return [], ["条款中没有可解析的 rules 列表；只提供控制权策略参考。"]

    policy_info = _effective_trigger_policy(row)
    run_view = _run_trigger_view(policy_info, row)
    # Derive runs per rule from executed rule events (only executed increments runs).
    executed_by_rule: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for event in events:
        if event.get("logical_type") != _RULE_EVENT:
            continue
        payload = event.get("payload") or {}
        if payload.get("executed") is True:
            executed_by_rule[str(payload.get("rule_id") or "")].append(event)
    # Activation time is needed for interval first_run=after_interval.
    activated_at: Optional[datetime] = None
    for event in events:
        if event.get("logical_type") == _ACTIVATED_EVENT:
            payload = event.get("payload") or {}
            activated_at = _parse_dt(payload.get("activated_at")) or event.get("occurred_dt")
    if activated_at is None and row is not None:
        row_activated = _parse_dt(getattr(row, "activated_at", None))
        if cutoff is None or (row_activated is not None and row_activated <= cutoff):
            activated_at = row_activated
    if activated_at is None and row is not None:
        row_created = _parse_dt(getattr(row, "created_at", None))
        if cutoff is None or (row_created is not None and row_created <= cutoff):
            activated_at = row_created

    current_status = str(getattr(row, "status", "") or "").upper() if row is not None else None
    pending: List[Dict[str, Any]] = []
    for rule in rules_raw:
        if not isinstance(rule, dict):
            continue
        rule_id = str(rule.get("rule_id") or "")
        if not rule_id:
            continue
        schedule = _rule_schedule_view(rule)
        executed_events = sorted(
            executed_by_rule.get(rule_id, []),
            key=lambda e: e.get("commit_order") if e.get("commit_order") is not None else 0,
        )
        runs = len(executed_events)
        exhausted = False
        if schedule["type"] == "once":
            exhausted = runs >= 1
        elif schedule["type"] == "interval":
            max_runs = schedule.get("max_runs")
            max_runs_int = int(max_runs) if isinstance(max_runs, (int, float)) and max_runs >= 1 else None
            if max_runs_int is not None and runs >= max_runs_int:
                exhausted = True
        if exhausted:
            continue
        last_executed_at: Optional[datetime] = (
            executed_events[-1].get("occurred_dt") if executed_events else None
        )
        # Determine eligibility time.
        eligible_at: Optional[datetime] = None
        eligible_basis: str = ""
        if schedule["type"] == "once":
            eligible_at = activated_at
            eligible_basis = "once rule; eligible once the contract is ACTIVE"
        elif schedule["type"] == "interval":
            interval_seconds = _finite(schedule.get("interval_seconds"))
            if interval_seconds is not None and interval_seconds > 0:
                if last_executed_at is not None:
                    eligible_at = last_executed_at + _timedelta_seconds(interval_seconds)
                    eligible_basis = "last executed rule event + interval_seconds"
                elif schedule.get("first_run") == "after_interval" and activated_at is not None:
                    eligible_at = activated_at + _timedelta_seconds(interval_seconds)
                    eligible_basis = "activated_at + interval_seconds (first_run=after_interval)"
                elif activated_at is not None:
                    eligible_at = activated_at
                    eligible_basis = "first_run=immediate"
        due = bool(eligible_at is not None and eligible_at <= reference_now)
        if eligible_at is None:
            due_state = "unknown"
        elif due:
            due_state = "due_at_cutoff"
        else:
            due_state = "waiting_until_due"
        # Determine current runnability: the row status is the current read-time status.
        runnable_now = bool(due and current_status == "ACTIVE")
        specs = _extract_transfer_specs(rule)
        right_credentials = [
            spec["symbol"]
            for spec in specs
            if spec.get("asset_type") == "RIGHT" and spec.get("symbol")
        ]
        right_views = [_right_projection_at(cid, reference_now) for cid in sorted(set(right_credentials))]
        right_precondition = None
        predicted_default = None
        if right_views:
            transferable = True
            for view in right_views:
                # A right leg can only succeed when the holder at cutoff is the
                # rule's payer and the right is valid.  Matching against the
                # spec is done below; the conservative signal is "some
                # referenced right is not currently valid".
                if not view.get("valid"):
                    transferable = False
            right_precondition = {
                "all_referenced_rights_currently_valid": transferable,
                "rights": right_views,
                "note": "只读投影；未执行任何权利核销或到期写入。",
            }
            if not transferable:
                predicted_default = {
                    "if_triggered_now_with_unchanged_state": "atomic_default",
                    "basis": "至少一份被引用的权利在截止点已失效/到期或不在可转让状态；含 RIGHT 的规则在权利不可用时整组不划转（见 contracts._apply_default_partial_fill）。",
                    "not_executed": True,
                }
        condition = rule.get("condition", True)
        static_condition = _static_condition_value(condition)
        if static_condition is False:
            condition_projection = "constant_false"
        elif static_condition is True:
            condition_projection = "constant_true"
        else:
            condition_projection = "depends_on_state_not_evaluated"
        pending.append(
            {
                "rule_id": rule_id,
                "runs_observed": runs,
                "schedule": schedule,
                "exhausted": False,
                "eligible_at": _iso(eligible_at),
                "eligible_basis": eligible_basis,
                "due_at_cutoff": due,
                "due_state": due_state,
                "contract_status_current": current_status,
                "runnable_now_if_condition_true": runnable_now,
                "condition": {
                    "expression": condition,
                    "projection": condition_projection,
                    "result_at_cutoff": static_condition if condition_projection.startswith("constant_") else None,
                    "note": "待执行规则不在本次读取中求值；只列出表达式/静态常量，避免用当前余额改写历史或制造预测。",
                },
                "formula": {
                    "status": "conditional_not_incurred",
                    "legs": [
                        {
                            "from": s.get("from"),
                            "to": s.get("to"),
                            "asset_type": s.get("asset_type"),
                            "symbol": s.get("symbol"),
                            "unit": _unit_for(s.get("asset_type") or ""),
                            "quantity": s.get("quantity"),
                            "quantity_kind": s.get("quantity_kind"),
                            "amount_status": "known"
                            if s.get("quantity_kind") in {"literal", "static_expression"}
                            else "depends_on_state_not_evaluated",
                        }
                        for s in specs
                    ],
                    "note": "规则尚未执行；这些金额是附条件条款，不是已成立应付，也不计入实付。",
                },
                "trigger": run_view,
                "right_precondition": right_precondition,
                "predicted_if_triggered_now": predicted_default,
                "control_window": _control_window(eligible_at, right_views),
            }
        )
    return pending, notes


def _timedelta_seconds(seconds: float):
    from datetime import timedelta

    return timedelta(seconds=float(seconds))


def _static_condition_value(expr: Any) -> Optional[bool]:
    """Return a constant condition result, or None when it depends on state."""

    if isinstance(expr, bool):
        return expr
    if not isinstance(expr, dict):
        return None
    op = expr.get("op")
    if op in {"and", "or"}:
        args = expr.get("args")
        if not isinstance(args, list) or not args:
            return None
        values = [_static_condition_value(a) for a in args]
        if any(v is None for v in values):
            return None
        return all(values) if op == "and" else any(values)  # type: ignore[arg-type]
    if op == "not":
        inner = _static_condition_value(expr.get("arg"))
        return None if inner is None else (not inner)
    if op in _COMPARE_OPS:
        left, left_refs = _static_value(expr.get("left"))
        right, right_refs = _static_value(expr.get("right"))
        if left_refs or right_refs:
            return None
        if left is None or right is None:
            return None
        return _static_compare(op, left, right)
    return None


def _control_window(eligible_at: Optional[datetime], right_views: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    if eligible_at is None:
        eligible_iso = None
    else:
        eligible_iso = _iso(eligible_at)
    expiries = []
    for view in right_views:
        dt = _parse_dt(view.get("expires_at"))
        if dt is not None:
            expiries.append((dt, view.get("credential_id")))
    if not expiries:
        return {
            "eligible_from": eligible_iso,
            "right_expires_at": None,
            "status": "unknown" if eligible_iso is None else "open_ended",
            "note": "没有可证明的规则截止时间；到期只来自权利凭证的 expires_at。",
        }
    expiry_dt, expiry_cid = min(expiries, key=lambda item: item[0])
    if eligible_at is None:
        status = "unknown"
    elif expiry_dt <= eligible_at:
        status = "expired_before_eligible"
    else:
        status = "open"
    return {
        "eligible_from": eligible_iso,
        "right_expires_at": _iso(expiry_dt),
        "right_expiring_credential": expiry_cid,
        "status": status,
        "note": "控制窗口仅由规则可执行时点与引用权利的 expires_at 推导；不是系统写入的到期义务。",
    }


# ---------------------------------------------------------------------------
# Cycle detection over the direct legs of one execution
# ---------------------------------------------------------------------------


def _cycle_graphs(legs: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    by_asset: Dict[Tuple[str, str], List[Tuple[int, Dict[str, Any]]]] = defaultdict(list)
    for index, leg in enumerate(legs):
        by_asset[(leg["asset_type"], leg["symbol"])].append((index, leg))
    results: List[Dict[str, Any]] = []
    for (asset, symbol), items in sorted(by_asset.items()):
        adjacency: Dict[str, List[Tuple[str, int]]] = defaultdict(list)
        nodes: set = set()
        for index, leg in items:
            adjacency[leg["from"]].append((leg["to"], index))
            nodes.add(leg["from"])
            nodes.add(leg["to"])
        cycles: List[Dict[str, Any]] = []
        seen: set = set()

        def canonical(accounts: Sequence[str]) -> Tuple[str, ...]:
            base = list(accounts[:-1])
            if not base:
                return tuple()
            rotations = [tuple(base[i:] + base[:i]) for i in range(len(base))]
            return min(rotations)

        def dfs(start: str, current: str, path_nodes: List[str], path_edges: List[int], visited: set) -> None:
            if len(cycles) >= 20:
                return
            for nxt, leg_index in adjacency.get(current, []):
                if nxt == start:
                    accounts = path_nodes + [start]
                    key = canonical(accounts)
                    if key not in seen:
                        seen.add(key)
                        cycles.append({"accounts": accounts, "leg_indices": path_edges + [leg_index]})
                elif nxt not in visited and len(path_edges) < len(nodes):
                    dfs(
                        start,
                        nxt,
                        path_nodes + [nxt],
                        path_edges + [leg_index],
                        visited | {nxt},
                    )

        for node in sorted(nodes):
            dfs(node, node, [node], [], {node})
        results.append(
            {
                "asset_type": asset,
                "symbol": symbol,
                "edge_count": len(items),
                "cycle_count": len(cycles),
                "cycles": cycles,
            }
        )
    return {
        "by_asset": results,
        "complete": True,
        "note": "仅检查本次已提交分录形成的直接环；不跨合约/跨交易追溯，也不把环内毛流量当净变化。",
    }


# ---------------------------------------------------------------------------
# Single execution explanation
# ---------------------------------------------------------------------------


def _is_visible(event: Dict[str, Any], as_of_dt: Optional[datetime]) -> bool:
    if as_of_dt is None:
        return True
    occurred = event.get("occurred_dt")
    return bool(occurred is not None and occurred <= as_of_dt)


def _event_order(event: Dict[str, Any]) -> int:
    value = event.get("commit_order")
    return int(value) if value is not None else -1


def _run_counts_for_target(
    events: Sequence[Dict[str, Any]],
    target_event: Dict[str, Any],
    rule_id: Optional[str],
) -> Dict[str, Any]:
    if rule_id is None:
        return {
            "attempt_index": None,
            "run_index": None,
            "runs_before": None,
            "runs_after": None,
        }
    same = sorted(
        [
            event
            for event in events
            if event.get("logical_type") == _RULE_EVENT
            and str((event.get("payload") or {}).get("rule_id") or "") == str(rule_id)
        ],
        key=_event_order,
    )
    target_order = _event_order(target_event)
    attempt_index = None
    runs_before = 0
    runs_after = 0
    for event in same:
        order = _event_order(event)
        executed = (event.get("payload") or {}).get("executed") is True
        if event.get("event_id") == target_event.get("event_id"):
            attempt_index = sum(
                1
                for other in same
                if _event_order(other) <= order
            )
        if order < target_order:
            if executed:
                runs_before += 1
        elif event.get("event_id") == target_event.get("event_id"):
            if executed:
                runs_after = runs_before + 1
            else:
                runs_after = runs_before
    if attempt_index is None:
        attempt_index = sum(1 for other in same if _event_order(other) <= target_order)
    if runs_after == 0 and runs_before > 0:
        runs_after = runs_before
    return {
        "attempt_index": attempt_index,
        "run_index": runs_before + 1 if (target_event.get("payload") or {}).get("executed") is True else None,
        "runs_before": runs_before,
        "runs_after": runs_after,
    }


def _match_actual_to_formula(
    actual_legs: Sequence[Dict[str, Any]],
    formula_legs: Sequence[Dict[str, Any]],
    fill_ratio: Optional[float],
) -> List[Dict[str, Any]]:
    """Annotate actual legs with the formula leg they likely satisfy."""

    used: set = set()
    ratio = fill_ratio if fill_ratio is not None else 1.0
    out: List[Dict[str, Any]] = []
    for leg in actual_legs:
        annotated = dict(leg)
        group = (leg["from"], leg["asset_type"], leg["symbol"])
        matched = None
        for index, formula_leg in enumerate(formula_legs):
            if index in used:
                continue
            if tuple(formula_leg.get("group") or ()) != group:
                continue
            fq = _finite(formula_leg.get("formula_quantity"))
            if fq is None:
                continue
            expected = fq * ratio
            if abs(expected - float(leg["quantity"])) <= max(1e-6, abs(expected) * 1e-6):
                matched = (index, fq)
                break
        if matched is not None:
            used.add(matched[0])
            annotated["matched_formula_leg_index"] = matched[0]
            annotated["matched_formula_quantity"] = matched[1]
        else:
            annotated["matched_formula_leg_index"] = None
            annotated["matched_formula_quantity"] = None
        out.append(annotated)
    return out


def _actual_block(
    *,
    entries: Sequence[Dict[str, Any]],
    legs: Sequence[Dict[str, Any]],
    unpaired: Sequence[Dict[str, Any]],
    state: str,
    proven_zero: bool,
    formula_all_zero: Optional[bool],
    notes: Sequence[str],
) -> Dict[str, Any]:
    summary = _actual_legs_summary(legs)
    cash_total = sum(float(leg["quantity"]) for leg in legs if leg["asset_type"] == "CASH")
    return {
        "state": state,
        "proven_zero": bool(proven_zero),
        "conflict": state in {"evidence_conflict", "unknown"},
        "cash_total": cash_total,
        "legs": [
            {
                "from": leg["from"],
                "to": leg["to"],
                "asset_type": leg["asset_type"],
                "symbol": leg["symbol"],
                "quantity": leg["quantity"],
                "unit": leg["unit"],
                "ledger_entry_ids": leg["ledger_entry_ids"],
                "matched_formula_leg_index": leg.get("matched_formula_leg_index"),
                "matched_formula_quantity": leg.get("matched_formula_quantity"),
            }
            for leg in legs
        ],
        "leg_count": len(legs),
        "by_asset_type": summary["by_asset_type"],
        "cash_arrived_by": summary["cash_arrived_by"],
        "cash_paid_by": summary["cash_paid_by"],
        "entry_count": len(entries),
        "unpaired_entries": list(unpaired),
        "formula_all_zero": formula_all_zero,
        "source": "ledger_entries WHERE event_id = settlement_event_id; paired debit/credit legs",
        "notes": list(notes),
    }


def _aggregate_changes(entries: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    totals: Dict[Tuple[str, str, str], float] = defaultdict(float)
    for entry in entries:
        key = (entry["account_id"], entry["asset_type"], entry["symbol"])
        totals[key] += float(entry["delta"])
    return [
        {
            "account": account,
            "asset_type": asset_type,
            "symbol": symbol,
            "delta": delta,
            "unit": _unit_for(asset_type),
            "entry_count": sum(
                1
                for entry in entries
                if entry["account_id"] == account
                and entry["asset_type"] == asset_type
                and entry["symbol"] == symbol
            ),
        }
        for (account, asset_type, symbol), delta in sorted(totals.items())
    ]


def _execution_summary(
    *,
    target_event: Dict[str, Any],
    execution: Dict[str, Any],
    actual: Dict[str, Any],
    formula: Dict[str, Any],
    settlement: Dict[str, Any],
    rights: Dict[str, Any],
    target: Optional[Dict[str, Any]],
    terms_selection: Dict[str, Any],
    notes: Sequence[str],
) -> str:
    parts: List[str] = []
    rule_id = execution.get("rule_id")
    if execution.get("kind") == "rule":
        if execution.get("executed"):
            prefix = f"合约规则 {rule_id} 第 {execution.get('run_index')} 次执行"
            if execution.get("attempt_index") and execution.get("attempt_index") != execution.get("run_index"):
                prefix += f"（该规则第 {execution.get('attempt_index')} 条规则回执）"
        else:
            prefix = f"合约规则 {rule_id} 的执行尝试"
    else:
        prefix = "合约结算（无规则执行事件）"
    actor = execution.get("actor")
    when = execution.get("executed_at")
    if execution.get("executed"):
        parts.append(
            f"{prefix}：由 {actor or '未记录身份'} 于 {when or '未记录时间'} 触发，计入执行次数 "
            f"(runs_before={execution.get('runs_before')}, runs_after={execution.get('runs_after')})。"
        )
    else:
        parts.append(f"{prefix}：由 {actor or '未记录身份'} 于 {when or '未记录时间'} 触发，但未执行。")

    state = execution.get("execution_state")
    if state == "schedule_blocked":
        parts.append("原因：调度条件未满足（schedule blocked）；未发生支付。")
    elif state == "condition_false":
        parts.append("条件不成立；未发生支付，runs 未增加。")
    elif state == "not_executed":
        parts.append("未执行；未发生支付，runs 未增加。")
    elif state == "not_attempted":
        parts.append("没有付款尝试或付款分录。")
    elif actual.get("state") == "paid":
        leg_texts = [
            f"{leg['from']} → {leg['to']} {_fmt_asset(leg['asset_type'], leg['symbol'], leg['quantity'])}"
            for leg in actual.get("legs", [])
        ]
        parts.append(f"实际完成 {actual.get('leg_count')} 笔划转：{'；'.join(leg_texts)}。")
    elif actual.get("state") == "executed_zero_paid":
        parts.append("实际支付为 0：账本没有对应实付分录，不得据此认定任何款项已支付给收款人。")
    elif actual.get("state") == "executed_zero_paid_unverified":
        parts.append("账本没有对应实付分录；不能证明款项已支付，也不能把无分录当作确定的零额公式。")
    elif actual.get("state") == "evidence_conflict":
        parts.append("执行事件与账本/违约记录不一致：不能据此断言实付金额或款项已支付。")
    elif actual.get("state") == "not_attempted":
        parts.append("本次未执行，未发生支付。")
    else:
        parts.append("实付金额无法由现有证据确定。")

    formula_status = formula.get("status")
    if formula_status == "not_incurred":
        parts.append("公式义务未发生。")
    elif formula_status == "known":
        formula_cash = formula.get("cash_total")
        if formula_cash is not None:
            parts.append(f"按式应付合计（现金）{_fmt(formula_cash)} 信用点。")
        if formula.get("fill_state") == "partial_or_default_scaled":
            parts.append(
                f"执行时发生默认缩放：fill_ratio={_fmt(formula.get('fill_ratio'))}；"
                "按式应付已由违约缺口/实付反推，缩放后实付见上。"
            )
        if actual.get("state") == "executed_zero_paid":
            formula_cash_total = formula.get("cash_total")
            if formula.get("fill_state") == "full" and formula_cash_total is not None and abs(formula_cash_total) <= _EPS:
                parts.append("按式应付为 0，执行但实付为 0。")
            elif formula_cash_total is not None:
                parts.append(f"按式应付 {_fmt(formula_cash_total)} 信用点，实付 0。")
    elif formula_status in {"unknown", "partial", "conflict"}:
        parts.append(
            "公式应付无法由现有证据确定（历史读值/条款版本/默认记录缺失或冲突）；"
            "不得用当前余额回算历史。"
        )

    if formula.get("shortfall_vs_actual") and formula["shortfall_vs_actual"].get("by_group"):
        parts.append(
            "公式与实付的缺口："
            + "；".join(
                f"{_fmt_asset(item['asset_type'], item['symbol'], item['quantity'])}"
                for item in formula["shortfall_vs_actual"]["by_group"]
            )
            + "。"
        )

    gaps: List[str] = []
    if formula.get("shortfall_event"):
        event_shortfall = formula["shortfall_event"]
        gaps.append(
            "违约事件记录的缺口："
            + ("；".join(
                f"{_fmt_asset(item['asset_type'], item['symbol'], item['quantity'])}"
                for item in event_shortfall["by_group"]
            ) if event_shortfall["by_group"] else "无")
        )
    if gaps:
        parts.append("；".join(gaps) + "。")

    if target is not None:
        formula_gap = target.get("formula_gap")
        actual_gap = target.get("actual_gap")
        parts.append(
            f"对调用者声明的目标 {_fmt(target.get('amount'))} 信用点："
            f"按式缺口 {_fmt(formula_gap) if formula_gap is not None else '未知'}，"
            f"实际缺口 {_fmt(actual_gap) if actual_gap is not None else '未知'}；"
            "该目标是外部声明，不是合约条款或可追索债务。"
        )

    parts.append(
        "独立债务与剩余可追索额：系统没有可核验的独立债务/原债余额/冲抵登记，"
        "不能从公式缺口或合同状态推断存在未偿债务。"
    )

    rights_transfers = rights.get("transfers") or []
    if rights_transfers:
        parts.append(
            "权利转移："
            + "；".join(
                f"{item['credential_id']} 由 {item['before']['holder']} 转给 {item['after']['holder']} "
                f"(version {item['version']})"
                for item in rights_transfers
            )
            + "。"
        )
    usage = rights.get("usage") or {}
    if usage.get("used_events"):
        parts.append("存在权利 USED 事件，但不能仅凭时间邻近归属于本次执行。")
    elif rights.get("referenced"):
        parts.append("未见权利 USED/核销回执：转让或持有不等于已使用/已履约。")

    parts.append(
        f"合约读取时状态：{settlement.get('contract_status_current')}；"
        "合约状态与 runs 本身不证明款项已支付，实付以账本分录为准；"
        "run_rules 的成功路径不写 CONTRACT_SETTLED 事件。"
    )
    if terms_selection.get("status") != "proven":
        parts.append("条款版本不可证明，条款相关结论已降级。")
    for note in notes[:2]:
        parts.append(note)
    return "".join(parts)


_DEFAULT_REASON_LABELS = {
    "insufficient_cash": "资金不足",
    "insufficient_position": "持仓不足",
    "right_expired": "权利已到期",
    "right_locked": "权利被锁定",
    "right_not_held": "权利未持有",
    "right_not_found": "权利不存在",
    "unsupported_asset": "不支持的资产",
    "ok": "可用量满足",
}


def _default_evidence_view(
    transfer_evidence: Any,
    *,
    fill_ratio: Optional[float],
    defaulted_event: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Summarise why a default/scaling happened from recorded availability.

    Only ``transfer_evidence`` is used for the reason; old events return
    ``present=False`` and the caller keeps the ``default_reason_not_recorded``
    unknown instead of guessing from current balances.
    """

    present = isinstance(transfer_evidence, dict)
    default_occurred = bool(fill_ratio is not None and fill_ratio < 1.0 - _EPS)
    out: Dict[str, Any] = {
        "present": present,
        "source": "transfer_evidence.availability" if present else "not_recorded",
        "default_occurred": default_occurred,
        "fill_ratio": fill_ratio,
        "min_fill_ratio": None,
        "raw_global_ratio": None,
        "global_ratio": None,
        "right_indivisible": None,
        "reasons": [],
        "reason_codes": [],
        "reason_labels": [],
        "policy_causes": [],
        "policy_cause_labels": [],
        "shortfall_by_from": {},
        "summary": "",
        "note": "",
    }
    te = transfer_evidence if isinstance(transfer_evidence, dict) else {}
    if present:
        min_fill = _finite(te.get("min_fill_ratio"))
        raw_ratio = _finite(te.get("raw_global_ratio"))
        global_ratio = _finite(te.get("global_ratio"))
        right_ind = bool(te.get("right_indivisible"))
        out.update(
            {
                "min_fill_ratio": min_fill,
                "raw_global_ratio": raw_ratio,
                "global_ratio": global_ratio,
                "right_indivisible": right_ind,
            }
        )
        reasons: List[Dict[str, Any]] = []
        raw_avail = te.get("availability")
        if isinstance(raw_avail, list):
            for item in raw_avail:
                if not isinstance(item, dict):
                    continue
                code = str(item.get("reason") or "")
                reasons.append(
                    {
                        "from": _norm(item.get("from")),
                        "asset_type": str(item.get("asset_type") or "").upper(),
                        "symbol": str(item.get("symbol")),
                        "required": _finite(item.get("required")),
                        "available": _finite(item.get("available")),
                        "ratio": _finite(item.get("ratio")),
                        "reason": code,
                        "label": _DEFAULT_REASON_LABELS.get(code, code),
                    }
                )
        out["reasons"] = reasons
        non_ok = [item for item in reasons if item["reason"] and item["reason"] != "ok"]
        codes = sorted({item["reason"] for item in non_ok})
        out["reason_codes"] = codes
        out["reason_labels"] = [_DEFAULT_REASON_LABELS.get(code, code) for code in codes]
        policy_causes: List[str] = []
        if min_fill is not None and raw_ratio is not None and raw_ratio < min_fill - _EPS:
            policy_causes.append("min_fill_ratio")
        if right_ind and raw_ratio is not None and raw_ratio < 1.0 - _EPS:
            policy_causes.append("right_indivisible")
        out["policy_causes"] = policy_causes
        out["policy_cause_labels"] = [
            "最低履行比例 min_fill_ratio"
            if cause == "min_fill_ratio"
            else "含不可分权利，整组原子处理（right_indivisible）"
            for cause in policy_causes
        ]
        shortfalls = te.get("shortfall_by_from")
        if not isinstance(shortfalls, dict) and defaulted_event is not None:
            shortfalls = (defaulted_event.get("payload") or {}).get("shortfall_by_from")
        out["shortfall_by_from"] = shortfalls if isinstance(shortfalls, dict) else {}
        if default_occurred:
            parts: List[str] = []
            if non_ok:
                parts.append(
                    "违约原因（执行记录）："
                    + "；".join(
                        f"{item['label']}（{item['reason']}；{item['from']} 需 {_fmt(item['required'])}、"
                        f"可用 {_fmt(item['available'])}）"
                        for item in non_ok
                    )
                )
            if policy_causes:
                parts.append("策略原因：" + "；".join(out["policy_cause_labels"]))
            if not non_ok and not policy_causes:
                parts.append("执行记录中的可用量原因均为 ok，且未见策略原因；需检查证据完整")
            parts.append(f"fill_ratio={_fmt(fill_ratio)}")
            out["summary"] = "。".join(parts) + "。"
        elif non_ok:
            out["summary"] = "可用量记录含非 ok 原因，但本次未发生默认缩放。"
        else:
            out["summary"] = "执行记录未显示违约原因（未发生默认缩放，可用量记录均为 ok 或为空）。"
        out["note"] = (
            "原因来自 transfer_evidence.availability / min_fill_ratio / raw_global_ratio / "
            "right_indivisible，是执行时的可用量记录，不是当前余额。"
        )
    else:
        if defaulted_event is not None or default_occurred:
            out["note"] = (
                "旧事件缺少 transfer_evidence；违约原因（资金不足/权利不可用等）不可考，"
                "只能记录 CONTRACT_DEFAULTED 的 fill_ratio 与 shortfall_by_from。"
            )
        else:
            out["note"] = "事件缺少 transfer_evidence；无违约原因可报告。"
    return out


def _canonical_leg_tuple(item: Dict[str, Any]) -> Tuple[str, str, str, str, float]:
    quantity = _finite(item.get("quantity"))
    return (
        _norm(item.get("from")),
        _norm(item.get("to")),
        str(item.get("asset_type") or "").upper(),
        str(item.get("symbol") or ""),
        round(float(quantity) if quantity is not None else 0.0, 9),
    )


def _reconcile_scaled_legs(
    transfer_evidence: Any,
    actual_legs: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    if not isinstance(transfer_evidence, dict) or not isinstance(
        transfer_evidence.get("scaled_legs"), list
    ):
        return {
            "available": False,
            "matches": None,
            "scaled_legs": [],
            "ledger_legs": [],
            "unmatched_scaled": [],
            "unmatched_ledger": [],
            "note": "事件缺少 transfer_evidence.scaled_legs；无法核对缩放后腿与账本分录。",
        }
    scaled = [
        {
            "from": _norm(item.get("from")),
            "to": _norm(item.get("to")),
            "asset_type": str(item.get("asset_type") or "").upper(),
            "symbol": str(item.get("symbol") or ""),
            "quantity": _finite(item.get("quantity")) or 0.0,
            "unit": _unit_for(item.get("asset_type") or ""),
        }
        for item in transfer_evidence.get("scaled_legs") or []
        if isinstance(item, dict)
    ]
    ledger = [
        {
            "from": leg["from"],
            "to": leg["to"],
            "asset_type": leg["asset_type"],
            "symbol": leg["symbol"],
            "quantity": leg["quantity"],
            "unit": leg["unit"],
        }
        for leg in actual_legs
    ]
    scaled_counter = Counter(_canonical_leg_tuple(item) for item in scaled)
    ledger_counter = Counter(_canonical_leg_tuple(item) for item in ledger)
    unmatched_scaled = []
    for item in scaled:
        key = _canonical_leg_tuple(item)
        if scaled_counter[key] > ledger_counter.get(key, 0):
            unmatched_scaled.append(item)
            scaled_counter[key] -= 1
    # Recompute counters for a clean comparison; simpler: compare multisets.
    scaled_counter = Counter(_canonical_leg_tuple(item) for item in scaled)
    ledger_counter = Counter(_canonical_leg_tuple(item) for item in ledger)
    unmatched_scaled = []
    for item in scaled:
        key = _canonical_leg_tuple(item)
        if scaled_counter[key] > 0 and ledger_counter.get(key, 0) > 0:
            scaled_counter[key] -= 1
            ledger_counter[key] -= 1
        else:
            unmatched_scaled.append(item)
    unmatched_ledger = []
    # Rebuild ledger counter once more against scaled to list unmatched ledger legs.
    scaled_remaining = Counter(_canonical_leg_tuple(item) for item in scaled)
    for item in ledger:
        key = _canonical_leg_tuple(item)
        if scaled_remaining.get(key, 0) > 0:
            scaled_remaining[key] -= 1
        else:
            unmatched_ledger.append(item)
    matches = not unmatched_scaled and not unmatched_ledger
    return {
        "available": True,
        "matches": bool(matches),
        "scaled_legs": scaled,
        "ledger_legs": ledger,
        "unmatched_scaled": unmatched_scaled,
        "unmatched_ledger": unmatched_ledger,
        "note": (
            "scaled_legs 是引擎在 apply_contract_transfers 前记录的缩放后腿；"
            "ledger_legs 是已提交分录按同额借贷配对得到的实际腿；"
            "两者应逐腿一致，实付金额仍以已提交账本为准。"
        ),
    }


def _formula_from_transfer_evidence(
    *,
    specs: Sequence[Dict[str, Any]],
    transfer_evidence: Dict[str, Any],
    actual_legs: Sequence[Dict[str, Any]],
    defaulted_event: Optional[Dict[str, Any]],
    fill_ratio: Optional[float],
    fill_ratio_source: Optional[str],
) -> Optional[Dict[str, Any]]:
    """Build the formula obligation from the execution's own recorded reads.

    ``quantity_reads[].quantity`` is the pre-scaling formula amount;
    ``availability[].required`` is the same obligation grouped by payer/asset;
    ``scaled_legs`` is the post-scaling amount the engine attempted to post.
    The ledger actual remains the separate proof of committed payment.
    """

    if not isinstance(transfer_evidence, dict):
        return None
    quantity_reads_raw = transfer_evidence.get("quantity_reads")
    if not isinstance(quantity_reads_raw, list):
        return None
    availability_raw = transfer_evidence.get("availability")
    availability: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    if isinstance(availability_raw, list):
        for item in availability_raw:
            if not isinstance(item, dict):
                continue
            group = (
                _norm(item.get("from")),
                str(item.get("asset_type") or "").upper(),
                str(item.get("symbol") or ""),
            )
            availability[group] = item
    reads_by_index: Dict[int, List[Dict[str, Any]]] = {}
    qty_by_index: Dict[int, Optional[float]] = {}
    for item in quantity_reads_raw:
        if not isinstance(item, dict):
            continue
        index = item.get("index")
        if not isinstance(index, int) or isinstance(index, bool):
            continue
        qty_by_index[index] = _finite(item.get("quantity"))
        reads_by_index[index] = [
            {"ref": str(reading.get("ref")), "value": reading.get("value")}
            for reading in (item.get("reads") or [])
            if isinstance(reading, dict) and reading.get("ref") is not None
        ]
    actual_groups: Dict[Tuple[str, str, str], float] = defaultdict(float)
    for leg in actual_legs:
        actual_groups[(leg["from"], leg["asset_type"], leg["symbol"])] += float(leg["quantity"])
    shortfalls: Dict[Tuple[str, str, str], float] = {}
    raw_short = transfer_evidence.get("shortfall_by_from")
    if not isinstance(raw_short, dict) and defaulted_event is not None:
        raw_short = (defaulted_event.get("payload") or {}).get("shortfall_by_from")
    if isinstance(raw_short, dict):
        for from_id, items in raw_short.items():
            if not isinstance(items, dict):
                continue
            for key, value in items.items():
                key_text = str(key)
                if ":" not in key_text:
                    continue
                asset, symbol = key_text.split(":", 1)
                amount = _finite(value)
                if amount is not None:
                    shortfalls[(_norm(from_id), asset.upper(), symbol)] = amount
    specs_list = list(specs or [])
    groups: set = set(availability) | set(actual_groups) | set(shortfalls)
    leg_rows: List[Dict[str, Any]] = []
    group_known_sum: Dict[Tuple[str, str, str], float] = defaultdict(float)
    group_unknown_count: Dict[Tuple[str, str, str], int] = defaultdict(int)
    spec_groups: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = defaultdict(list)
    for spec in specs_list:
        if spec.get("from") and spec.get("asset_type") and spec.get("symbol") is not None:
            group = (spec["from"], spec["asset_type"], spec["symbol"])
            spec_groups[group].append(spec)
            groups.add(group)
    conflict = False
    if specs_list:
        for spec in specs_list:
            index = spec.get("index")
            group = (
                (spec.get("from"), spec.get("asset_type"), spec.get("symbol"))
                if spec.get("from") and spec.get("asset_type") and spec.get("symbol") is not None
                else None
            )
            static_q = (
                spec.get("quantity")
                if spec.get("quantity_kind") in {"literal", "static_expression"}
                and spec.get("quantity") is not None
                else None
            )
            fq: Optional[float] = None
            fstatus = "unknown"
            basis: Optional[str] = None
            reads: List[Dict[str, Any]] = []
            if index in qty_by_index and qty_by_index[index] is not None:
                fq = float(qty_by_index[index])
                fstatus = "recorded"
                basis = "transfer_evidence.quantity_reads (evaluated at execution)"
                reads = reads_by_index.get(index, [])
            elif static_q is not None:
                fq = float(static_q)
                fstatus = "known_from_terms"
                basis = "static clause quantity (transfer evidence entry missing)"
            row = {
                "index": index,
                "from": spec.get("from"),
                "to": spec.get("to"),
                "asset_type": spec.get("asset_type"),
                "symbol": spec.get("symbol"),
                "unit": _unit_for(spec.get("asset_type") or ""),
                "listed_quantity": static_q,
                "listed_quantity_kind": spec.get("quantity_kind"),
                "formula_quantity": fq,
                "formula_status": fstatus,
                "basis": basis,
                "group": list(group) if group else None,
                "group_formula_total": None,
                "reads": reads,
            }
            leg_rows.append(row)
            if group is not None:
                if fq is not None:
                    group_known_sum[group] += fq
                else:
                    group_unknown_count[group] += 1
    group_qty: Dict[Tuple[str, str, str], Optional[float]] = {}
    group_basis: Dict[Tuple[str, str, str], Optional[str]] = {}
    for group in sorted(groups):
        avail = availability.get(group)
        required = _finite(avail.get("required")) if isinstance(avail, dict) else None
        if required is not None:
            qty = required
            basis = "transfer_evidence.availability.required"
            if (
                group in spec_groups
                and group_unknown_count.get(group, 0) == 0
                and abs(group_known_sum.get(group, 0.0) - required)
                > max(1e-6, abs(required) * 1e-6)
            ):
                conflict = True
                basis += "; conflict_with_sum_of_quantity_reads"
        elif group in spec_groups and group_unknown_count.get(group, 0) == 0:
            qty = float(group_known_sum.get(group, 0.0))
            basis = "sum of transfer_evidence.quantity_reads"
        elif group in actual_groups and fill_ratio is not None and fill_ratio > _EPS:
            qty = float(actual_groups[group]) / float(fill_ratio)
            basis = "actual_ledger_quantity / fill_ratio (availability entry missing)"
        else:
            qty = None
            basis = "formula quantity not recorded for this group"
        group_qty[group] = qty
        group_basis[group] = basis

    # Assign group totals / derive a single missing leg where possible.
    if specs_list:
        for row in leg_rows:
            group = tuple(row["group"]) if row.get("group") else None
            if group is None:
                continue
            row["group_formula_total"] = group_qty.get(group)
            if row["formula_status"] == "unknown" and group_qty.get(group) is not None:
                if group_unknown_count.get(group, 0) == 1:
                    row["formula_quantity"] = max(
                        0.0, float(group_qty[group]) - float(group_known_sum.get(group, 0.0))
                    )
                    row["formula_status"] = "derived_from_group_total"
                    row["basis"] = "group required minus other recorded formula legs"
    else:
        # Terms unavailable: groups still come from availability; when full fill
        # is recorded, scaled_legs == formula legs, otherwise only group totals.
        if fill_ratio is not None and fill_ratio >= 1.0 - _EPS:
            scaled_raw = transfer_evidence.get("scaled_legs")
            if isinstance(scaled_raw, list):
                for item in scaled_raw:
                    if not isinstance(item, dict):
                        continue
                    quantity = _finite(item.get("quantity"))
                    if quantity is None:
                        continue
                    group = (
                        _norm(item.get("from")),
                        str(item.get("asset_type") or "").upper(),
                        str(item.get("symbol") or ""),
                    )
                    leg_rows.append(
                        {
                            "index": None,
                            "from": group[0],
                            "to": _norm(item.get("to")),
                            "asset_type": group[1],
                            "symbol": group[2],
                            "unit": _unit_for(group[1]),
                            "listed_quantity": None,
                            "listed_quantity_kind": None,
                            "formula_quantity": float(quantity),
                            "formula_status": "recorded_from_scaled_legs_full_fill",
                            "basis": "full fill: scaled_legs equals formula legs; legs attributed from scaled_legs",
                            "group": list(group),
                            "group_formula_total": group_qty.get(group),
                            "reads": [],
                        }
                    )

    # by_group and shortfall vs actual.
    all_groups_known = all(group_qty.get(group) is not None for group in groups)
    by_group: List[Dict[str, Any]] = []
    diffs: List[Dict[str, Any]] = []
    asset_diffs: Dict[str, float] = defaultdict(float)
    by_asset: Dict[str, float] = defaultdict(float)
    for group in sorted(groups):
        qty = group_qty.get(group)
        actual = actual_groups.get(group, 0.0)
        short_event = shortfalls.get(group)
        group_consistent = qty is not None
        if qty is not None:
            key = group[1] if group[1] == "CASH" else f"{group[1]}:{group[2]}"
            by_asset[key] += float(qty)
            if short_event is not None:
                expected_short = max(0.0, float(qty) - actual)
                if abs(short_event - expected_short) > max(1e-6, abs(float(qty)) * 1e-6):
                    group_consistent = False
                    conflict = True
            diff = float(qty) - actual
            if abs(diff) > 1e-6:
                diffs.append(
                    {
                        "from": group[0],
                        "asset_type": group[1],
                        "symbol": group[2],
                        "quantity": diff,
                        "unit": _unit_for(group[1]),
                        "basis": "formula_minus_actual",
                    }
                )
                asset_diffs[key] += diff
        by_group.append(
            {
                "from": group[0],
                "asset_type": group[1],
                "symbol": group[2],
                "quantity": qty,
                "actual": actual,
                "shortfall_event": short_event,
                "basis": group_basis.get(group),
                "consistent": group_consistent,
                "unit": _unit_for(group[1]),
            }
        )
    if all_groups_known:
        status = "conflict" if conflict else "known"
    elif any(qty is not None for qty in group_qty.values()):
        status = "conflict" if conflict else "partial"
    else:
        status = "conflict" if conflict else "unknown"
    formula_cash_total = (
        sum(float(v) for group, v in group_qty.items() if group[1] == "CASH" and v is not None)
        if all_groups_known
        else None
    )
    shortfall_vs_actual = None
    if all_groups_known:
        shortfall_vs_actual = {
            "by_group": diffs,
            "cash_total": sum(float(d["quantity"]) for d in diffs if d["asset_type"] == "CASH"),
            "quantity_total_by_asset": dict(sorted(asset_diffs.items())),
            "source": "formula_groups_minus_actual_legs",
        }
    shortfall_event = None
    if shortfalls:
        shortfall_event = {
            "by_group": [
                {
                    "from": group[0],
                    "asset_type": group[1],
                    "symbol": group[2],
                    "quantity": qty,
                    "unit": _unit_for(group[1]),
                }
                for group, qty in sorted(shortfalls.items())
            ],
            "cash_total": sum(qty for group, qty in shortfalls.items() if group[1] == "CASH"),
            "source": "transfer_evidence.shortfall_by_from",
        }
    if fill_ratio is not None and fill_ratio < 1.0 - _EPS:
        fill_state = "partial_or_default_scaled"
    elif defaulted_event is not None:
        fill_state = "defaulted"
    else:
        fill_state = "full"
    notes = [
        "公式应付来自执行记录的 transfer_evidence.quantity_reads 与 availability.required；"
        "未用当前余额或条款重算公式金额。",
        "scaled_legs 为缩放后实付腿；实际已提交付款仍以账本分录为准（见 transfer_evidence.scaled_ledger）。",
    ]
    if conflict:
        notes.append("transfer_evidence 内部记录不一致（quantity_reads/availability/shortfall）；已标 conflict。")
    leg_rows.sort(key=lambda row: (row.get("index") if row.get("index") is not None else 10**9, row.get("from") or ""))
    return {
        "status": status,
        "source": "transfer_evidence",
        "terms_assisted": bool(specs_list),
        "fill_state": fill_state,
        "cash_total": formula_cash_total,
        "by_asset": dict(sorted(by_asset.items())) if all_groups_known else {},
        "by_group": by_group,
        "legs": leg_rows,
        "shortfall_vs_actual": shortfall_vs_actual,
        "shortfall_event": shortfall_event,
        "fill_ratio": fill_ratio,
        "fill_ratio_source": fill_ratio_source,
        "notes": notes,
    }


def _formula_evidence_coverage(
    specs: Sequence[Dict[str, Any]],
    transfer_evidence: Any,
) -> Tuple[List[str], Dict[int, Dict[str, Any]]]:
    """Return (missing refs, per-spec recorded read map) for formula reads."""

    reads_by_index: Dict[int, List[Dict[str, Any]]] = {}
    if isinstance(transfer_evidence, dict) and isinstance(
        transfer_evidence.get("quantity_reads"), list
    ):
        for item in transfer_evidence.get("quantity_reads") or []:
            if not isinstance(item, dict):
                continue
            index = item.get("index")
            if not isinstance(index, int) or isinstance(index, bool):
                continue
            reads_by_index[index] = [
                {"ref": str(r.get("ref")), "value": r.get("value")}
                for r in (item.get("reads") or [])
                if isinstance(r, dict) and r.get("ref") is not None
            ]
    missing: List[str] = []
    per_spec: Dict[int, Dict[str, Any]] = {}
    for spec in specs:
        index = spec.get("index")
        refs = list(spec.get("refs") or [])
        recorded = reads_by_index.get(index)
        recorded_refs = {str(r["ref"]) for r in recorded} if recorded is not None else set()
        spec_missing = [ref for ref in refs if ref not in recorded_refs]
        missing.extend(spec_missing)
        per_spec[index if isinstance(index, int) else -1] = {
            "recorded": recorded is not None,
            "reads": recorded or [],
            "missing": sorted(set(spec_missing)),
        }
    return sorted(set(missing)), per_spec


def _build_execution(
    *,
    contract_id: str,
    row: Any,
    events: Sequence[Dict[str, Any]],
    target_event: Dict[str, Any],
    as_of_dt: Optional[datetime],
    reference_now: datetime,
    observer: Any,
    target_amount: Optional[float] = None,
    selection_extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    visible_events = [event for event in events if _is_visible(event, as_of_dt)]
    is_rule = target_event.get("logical_type") == _RULE_EVENT
    is_manual = target_event.get("logical_type") in {_SETTLED_EVENT, _DEFAULTED_EVENT}
    if not (is_rule or is_manual):
        raise ValueError("target event is not a rule/settlement receipt")
    payload = target_event.get("payload") or {}
    condition_evidence = (
        payload.get("condition_evidence")
        if isinstance(payload.get("condition_evidence"), dict)
        else None
    )
    transfer_evidence = (
        payload.get("transfer_evidence")
        if isinstance(payload.get("transfer_evidence"), dict)
        else None
    )
    if is_rule:
        rule_id: Optional[str] = str(payload.get("rule_id") or "") or None
        executed = payload.get("executed") is True
        evaluated_raw = payload.get("evaluated")
        evaluated: Optional[bool] = None if evaluated_raw is None else bool(evaluated_raw)
        reason = payload.get("reason")
        settlement_id = payload.get("settlement_event_id") if executed else None
        executed_at = str(payload.get("executed_at") or target_event.get("occurred_at") or "") or None
        kind = "rule"
    else:
        rule_id = None
        executed = True
        evaluated = None
        reason = None
        settlement_id = payload.get("settlement_event_id")
        executed_at = str(
            payload.get("settled_at")
            or payload.get("defaulted_at")
            or target_event.get("occurred_at")
            or ""
        ) or None
        kind = "manual_settle"
    actor = _event_actor_id(target_event)
    run_info = _run_counts_for_target(events, target_event, rule_id)
    attempt_index = run_info["attempt_index"]
    run_index = run_info["run_index"]
    runs_before = run_info["runs_before"]
    runs_after = run_info["runs_after"]

    # Defaulted event tied to this settlement id.
    defaulted_events = [
        event
        for event in events
        if event.get("logical_type") == _DEFAULTED_EVENT
        and settlement_id is not None
        and str((event.get("payload") or {}).get("settlement_event_id") or "") == str(settlement_id)
    ]
    defaulted_events.sort(key=_event_order)
    defaulted_event = defaulted_events[0] if defaulted_events else None
    if defaulted_event is not None:
        fill_ratio = _finite((defaulted_event.get("payload") or {}).get("fill_ratio"))
        fill_source = "contract.defaulted.fill_ratio"
    elif executed and settlement_id is not None:
        fill_ratio = 1.0
        fill_source = "inferred_full_fill: no CONTRACT_DEFAULTED event for this settlement id"
    else:
        fill_ratio = None
        fill_source = None
    evidence_conflicts: List[Dict[str, Any]] = []
    if transfer_evidence is not None:
        evidence_fill = _finite(transfer_evidence.get("fill_ratio"))
        if evidence_fill is not None:
            if defaulted_event is not None and fill_ratio is not None and abs(fill_ratio - evidence_fill) > 1e-9:
                evidence_conflicts.append(
                    {
                        "code": "fill_ratio_conflict",
                        "transfer_evidence": evidence_fill,
                        "contract_defaulted": fill_ratio,
                        "note": "transfer_evidence.fill_ratio 与 CONTRACT_DEFAULTED.fill_ratio 不一致。",
                    }
                )
            if defaulted_event is None and evidence_fill < 1.0 - _EPS:
                evidence_conflicts.append(
                    {
                        "code": "defaulted_event_missing",
                        "transfer_evidence_fill_ratio": evidence_fill,
                        "note": "transfer_evidence 记录 fill_ratio<1，但未找到对应 CONTRACT_DEFAULTED 事件。",
                    }
                )
            if defaulted_event is not None and evidence_fill >= 1.0 - _EPS:
                evidence_conflicts.append(
                    {
                        "code": "defaulted_event_contradicts_evidence",
                        "transfer_evidence_fill_ratio": evidence_fill,
                        "note": "存在 CONTRACT_DEFAULTED 事件，但 transfer_evidence 记录 fill_ratio≈1。",
                    }
                )
            fill_ratio = float(evidence_fill)
            fill_source = "transfer_evidence.fill_ratio"

    # Terms version in force at execution.
    timeline = _build_terms_timeline(contract_id, row, events)
    terms_selection = _select_terms_for_execution(timeline, target_event)
    terms_proven = terms_selection.get("status") == "proven" and isinstance(terms_selection.get("terms"), dict)
    rule: Optional[Dict[str, Any]] = None
    rule_found = False
    specs: List[Dict[str, Any]] = []
    condition_expr: Any = None
    if is_rule:
        if terms_proven:
            rule = _rule_by_id(terms_selection.get("terms"), rule_id)
            rule_found = rule is not None
            if rule is not None:
                specs = _extract_transfer_specs(rule)
                condition_expr = rule.get("condition", True)
    else:
        raw_transfers = (terms_selection.get("terms") or {}).get("transfers") if terms_proven else None
        if isinstance(raw_transfers, list):
            specs = _extract_transfer_specs({"transfers": raw_transfers})

    # Condition: outcome comes from the recorded event; reads/expressions only
    # when the clause version is proven.
    if is_rule:
        if executed:
            condition_result: Optional[bool] = True
            condition_result_basis = "executed=true implies the condition evaluated true (run_rules only reaches actions when condition passes)"
        elif evaluated is True and str(reason or "") == "condition false":
            condition_result = False
            condition_result_basis = "event reason='condition false' (evaluated=true)"
        elif evaluated is False:
            condition_result = None
            condition_result_basis = "event evaluated=false / reason='schedule blocked'; condition not evaluated"
        else:
            condition_result = None
            condition_result_basis = "no condition result recorded"
    else:
        condition_result = None
        condition_result_basis = "manual settlement has no rule condition"

    # Recorded condition evidence (new events only).  Old events have
    # ``condition_evidence=None`` and stay on the explicit unknown path.
    condition_evidence_reads: Dict[str, Any] = {}
    condition_recorded_reads: List[Dict[str, Any]] = []
    condition_recorded_comparisons: List[Dict[str, Any]] = []
    if condition_evidence is not None:
        raw_reads = condition_evidence.get("reads")
        if isinstance(raw_reads, list):
            for item in raw_reads:
                if not isinstance(item, dict) or item.get("ref") is None:
                    continue
                ref = str(item["ref"])
                condition_evidence_reads[ref] = item.get("value")
                condition_recorded_reads.append({"ref": ref, "value": item.get("value")})
        raw_comparisons = condition_evidence.get("comparisons")
        if isinstance(raw_comparisons, list):
            condition_recorded_comparisons = [
                dict(item) for item in raw_comparisons if isinstance(item, dict)
            ]
    condition_evidence_status = (
        "recorded"
        if condition_evidence is not None
        and (
            isinstance(condition_evidence.get("result"), bool)
            or condition_recorded_reads
            or condition_recorded_comparisons
        )
        else "missing"
    )
    evidence_result = (
        condition_evidence.get("result")
        if isinstance(condition_evidence, dict)
        and isinstance(condition_evidence.get("result"), bool)
        else None
    )
    if evidence_result is not None:
        if condition_result is not None and condition_result != evidence_result:
            evidence_conflicts.append(
                {
                    "code": "condition_result_conflict",
                    "condition_evidence_result": evidence_result,
                    "event_path_result": condition_result,
                    "note": "condition_evidence.result 与事件执行路径推导的条件结果不一致。",
                }
            )
        if condition_result is None:
            condition_result = evidence_result
            condition_result_basis = "condition_evidence.result (run_rules event carried condition trace)"

    condition_unresolved: List[Dict[str, Any]] = []

    def _recorded_readings_for_refs(
        refs: Sequence[str], missing_map: Dict[str, Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for ref in refs:
            if ref in condition_evidence_reads:
                out.append(
                    {
                        "ref": ref,
                        "value": condition_evidence_reads[ref],
                        "value_status": "recorded",
                        "basis": "condition_evidence.reads (recorded at execution; not current state)",
                    }
                )
            elif ref in missing_map:
                out.append(missing_map[ref])
            else:
                out.append(
                    {
                        "ref": ref,
                        "value": None,
                        "value_status": "unknown",
                        "reason": "该变量未被 condition_evidence 记录，且不能从事件重建。",
                    }
                )
        return out

    if is_rule and rule is not None:
        probe = _analyze_condition(condition_expr, condition_result, {})
        refs = probe.get("read_refs") or []
        should_resolve = condition_result is not None or evaluated is True
        condition_known_values: Dict[str, Any] = {}
        missing_reads: List[Dict[str, Any]] = []
        missing_notes: List[str] = []
        if should_resolve:
            recorded_values = {
                ref: condition_evidence_reads[ref]
                for ref in refs
                if ref in condition_evidence_reads
            }
            remaining_refs = [ref for ref in refs if ref not in condition_evidence_reads]
            if remaining_refs:
                (
                    rebuilt_values,
                    rebuilt_readings,
                    rebuilt_unresolved,
                    rebuilt_notes,
                ) = _resolve_condition_reads(
                    remaining_refs,
                    contract_id=contract_id,
                    target_event=target_event,
                    all_events_loader=_load_all_events,
                )
                condition_unresolved = rebuilt_unresolved
                missing_reads = rebuilt_readings
                missing_notes = rebuilt_notes
                condition_known_values.update(rebuilt_values)
            condition_known_values.update(recorded_values)
        analysis = _analyze_condition(condition_expr, condition_result, condition_known_values)
        if should_resolve:
            missing_map = {
                str(item.get("ref")): item for item in missing_reads if item.get("ref")
            }
            readings = _recorded_readings_for_refs(refs, missing_map)
            # Recorded reads not present in the parsed expression are still
            # execution-time facts (e.g. terms version unverified/wrong).
            for item in condition_recorded_reads:
                if item["ref"] not in refs:
                    readings.append(
                        {
                            "ref": item["ref"],
                            "value": item["value"],
                            "value_status": "recorded",
                            "basis": "condition_evidence.reads (recorded at execution)",
                            "in_expression": False,
                        }
                    )
        else:
            readings = []
            missing_reads = []
        condition = {
            **analysis,
            "expression_status": "proven_terms_snapshot",
            "result": condition_result,
            "result_basis": condition_result_basis,
            "readings": readings,
            "recorded_reads": condition_recorded_reads
            if condition_evidence_status == "recorded"
            else [],
            "recorded_comparisons": condition_recorded_comparisons
            if condition_evidence_status == "recorded"
            else [],
            "evidence_status": condition_evidence_status,
            "unresolved": condition_unresolved,
            "notes": list(analysis.get("notes") or [])
            + list(missing_notes)
            + (
                []
                if should_resolve
                else ["本次未对条件求值；未求值的分支不补读变量（设计 14 §2）。"]
            ),
        }
        static_value = _static_condition_value(condition_expr)
        if static_value is not None and condition_result is not None and static_value != condition_result:
            condition["consistency"] = "conflict"
            condition.setdefault("conflicts", []).append(
                {
                    "code": "static_condition_conflicts_with_recorded_result",
                    "static_result": static_value,
                    "event_result": condition_result,
                }
            )
            condition.setdefault("notes", []).append(
                "静态条件结果与事件记录的执行结果冲突：所选条款快照或事件证据可能不完整。"
            )
        condition["static_result"] = static_value
    elif is_rule:
        recorded_readings = [
            {
                "ref": item["ref"],
                "value": item["value"],
                "value_status": "recorded",
                "basis": "condition_evidence.reads (recorded at execution; clause version unverified)",
            }
            for item in (
                condition_recorded_reads if condition_evidence_status == "recorded" else []
            )
        ]
        condition = {
            "expression": None,
            "expression_status": "unknown_terms_version",
            "result": condition_result,
            "result_basis": condition_result_basis,
            "read_refs": [],
            "readings": recorded_readings,
            "recorded_reads": condition_recorded_reads
            if condition_evidence_status == "recorded"
            else [],
            "recorded_comparisons": condition_recorded_comparisons
            if condition_evidence_status == "recorded"
            else [],
            "evidence_status": condition_evidence_status,
            "read_constraints": [],
            "comparisons": [],
            "unresolved": [],
            "consistency": "unknown",
            "notes": [
                "条款版本不可证明，无法给出当时的条件表达式或阈值；"
                "如事件带有 condition_evidence，其实际读值仍按记录展示；"
                "旧事件没有该证据时保持 unknown。"
            ],
        }
    else:
        condition = {
            "expression": None,
            "expression_status": "not_applicable",
            "result": None,
            "result_basis": condition_result_basis,
            "read_refs": [],
            "readings": [],
            "recorded_reads": [],
            "recorded_comparisons": [],
            "evidence_status": "not_applicable",
            "read_constraints": [],
            "comparisons": [],
            "unresolved": [],
            "consistency": "not_applicable",
            "notes": [],
        }

    # Ledger / actual legs.
    entries = _ledger_entries_for_event(settlement_id) if settlement_id else []
    legs, unpaired = _ledger_legs(entries)
    actual_notes: List[str] = []

    # Prefer the execution's own transfer evidence; old events fall back to
    # the execution-path inference (fill ratio / shortfall payload / ledger).
    evidence_formula = None
    if executed and isinstance(transfer_evidence, dict):
        evidence_formula = _formula_from_transfer_evidence(
            specs=specs,
            transfer_evidence=transfer_evidence,
            actual_legs=legs,
            defaulted_event=defaulted_event,
            fill_ratio=fill_ratio,
            fill_ratio_source=fill_source,
        )
    formula = evidence_formula if evidence_formula is not None else _compute_formula(
        specs,
        actual_legs=legs,
        actual_entries=entries,
        executed=executed,
        defaulted_event=defaulted_event,
        settlement_event_id=settlement_id,
        fill_ratio=fill_ratio,
        fill_ratio_source=fill_source,
    )
    formula_all_zero: Optional[bool] = None
    if formula.get("status") == "known":
        groups = formula.get("by_group") or []
        formula_all_zero = all(
            abs(_finite(group.get("quantity")) or 0.0) <= _EPS for group in groups
        )
    formula_legs_annotated = _match_actual_to_formula(legs, formula.get("legs") or [], fill_ratio)
    scaled_reconciliation = _reconcile_scaled_legs(transfer_evidence, legs)
    if transfer_evidence is not None:
        if not scaled_reconciliation.get("available"):
            evidence_conflicts.append(
                {
                    "code": "transfer_evidence_scaled_legs_missing",
                    "note": "transfer_evidence 存在但缺少可解析的 scaled_legs，无法核对缩放腿与账本。",
                }
            )
        elif not scaled_reconciliation.get("matches"):
            evidence_conflicts.append(
                {
                    "code": "scaled_legs_ledger_mismatch",
                    "unmatched_scaled": scaled_reconciliation.get("unmatched_scaled"),
                    "unmatched_ledger": scaled_reconciliation.get("unmatched_ledger"),
                    "note": "transfer_evidence.scaled_legs 与账本实际分录不一致；不能无矛盾地断言实付。",
                }
            )
    default_evidence = _default_evidence_view(
        transfer_evidence,
        fill_ratio=fill_ratio,
        defaulted_event=defaulted_event,
    )
    formula_missing_refs, formula_reads_per_spec = _formula_evidence_coverage(
        specs if executed else [], transfer_evidence
    )

    conflict = False
    if not executed:
        actual_state = "not_attempted"
        proven_zero = True
        actual_notes.append("本次未执行；没有付款尝试，也没有付款分录。")
    elif entries:
        actual_state = "paid"
        proven_zero = False
        if not legs:
            conflict = True
            actual_state = "evidence_conflict"
            actual_notes.append("账本有分录，但无法配对成完整的收款/付款腿。")
        if unpaired:
            conflict = True
            actual_state = "evidence_conflict"
            actual_notes.append("账本存在无法配对的单边分录；不能可靠给出实付腿。")
        if defaulted_event is not None and fill_ratio is not None:
            if fill_ratio <= _EPS:
                conflict = True
                actual_state = "evidence_conflict"
                actual_notes.append("违约事件记录 fill_ratio=0，但账本存在实付分录；事件与账本不一致。")
            elif fill_ratio >= 1.0 - _EPS:
                conflict = True
                actual_state = "evidence_conflict"
                actual_notes.append("违约事件记录 fill_ratio≈1，与违约含义不一致。")
    elif defaulted_event is not None:
        if fill_ratio is None:
            actual_state = "unknown"
            proven_zero = False
            actual_notes.append("违约事件缺少可解析的 fill_ratio；不能确定账本无分录是否为确定的实付零。")
        elif fill_ratio <= _EPS:
            actual_state = "executed_zero_paid"
            proven_zero = True
            actual_notes.append(
                "违约事件记录 fill_ratio=0；账本无分录，缩放后实付为空；执行次数已增加。"
            )
        else:
            actual_state = "evidence_conflict"
            proven_zero = False
            conflict = True
            actual_notes.append(
                f"违约事件记录 fill_ratio={fill_ratio}，按引擎应产生正数缩放的实付分录，但账本没有分录。"
            )
    elif fill_ratio is not None and fill_ratio >= 1.0 - _EPS:
        if formula.get("status") == "known" and formula_all_zero:
            actual_state = "executed_zero_paid"
            proven_zero = True
            actual_notes.append("按式应付为 0；执行但账本无分录，实付为零。")
        elif formula.get("status") == "conflict":
            actual_state = "evidence_conflict"
            proven_zero = False
            conflict = True
            actual_notes.append("账本无分录，但条款静态金额与全履行路径冲突；不能断言实付金额。")
        else:
            actual_state = "executed_zero_paid_unverified"
            proven_zero = False
            actual_notes.append(
                "账本无分录；按全履行路径这要求公式应付为零，但现有条款/读值证据不足以独立证明，"
                "不认定款项已支付，也不把无分录当作确定的零额义务。"
            )
    else:
        actual_state = "unknown"
        proven_zero = False
        actual_notes.append("缺少可证明的缩放比例或违约记录，不能确定实付。")

    if evidence_conflicts:
        conflict = True
        if actual_state not in {"evidence_conflict", "not_attempted"}:
            actual_state = "evidence_conflict"
            proven_zero = False
        actual_notes.append(
            "执行证据内部不一致或与账本不一致："
            + "；".join(str(item.get("code")) for item in evidence_conflicts)
            + "。"
        )

    actual = _actual_block(
        entries=entries,
        legs=formula_legs_annotated,
        unpaired=unpaired,
        state=actual_state,
        proven_zero=proven_zero,
        formula_all_zero=formula_all_zero,
        notes=actual_notes,
    )
    actual["cash_total"] = sum(
        float(leg["quantity"]) for leg in formula_legs_annotated if leg["asset_type"] == "CASH"
    )
    actual_summary = _actual_legs_summary(formula_legs_annotated)
    actual["by_asset_type"] = actual_summary["by_asset_type"]
    actual["cash_arrived_by"] = actual_summary["cash_arrived_by"]
    actual["cash_paid_by"] = actual_summary["cash_paid_by"]

    # Execution-state classification for the summary/assertions.
    if is_rule and not executed:
        if evaluated is False:
            execution_state = "schedule_blocked"
        elif str(reason or "") == "condition false":
            execution_state = "condition_false"
        else:
            execution_state = "not_executed"
    elif actual_state == "paid":
        if defaulted_event is not None or (fill_ratio is not None and fill_ratio < 1.0 - _EPS):
            execution_state = "executed_defaulted_partial"
        else:
            execution_state = "executed_paid"
    elif actual_state == "executed_zero_paid":
        if defaulted_event is not None:
            execution_state = "executed_defaulted_zero_paid"
        else:
            execution_state = "executed_zero_paid"
    elif actual_state == "executed_zero_paid_unverified":
        execution_state = "executed_zero_paid_unverified"
    elif actual_state == "evidence_conflict":
        execution_state = "evidence_conflict"
    elif actual_state == "not_attempted":
        execution_state = "not_attempted"
    else:
        execution_state = "executed_unknown"

    # Rights.
    right_legs = [leg for leg in formula_legs_annotated if leg["asset_type"] == "RIGHT"]
    right_transfers = _right_transfer_views(settlement_id, right_legs)
    referenced_credentials = sorted(
        {
            str(spec.get("symbol"))
            for spec in specs
            if spec.get("asset_type") == "RIGHT" and spec.get("symbol")
        }
        | {str(leg["symbol"]) for leg in right_legs}
    )
    referenced_views = [
        _right_projection_at(credential_id, reference_now) for credential_id in referenced_credentials
    ]
    usage = _right_usage_view(referenced_credentials, at=reference_now)
    rights = {
        "transfers": right_transfers,
        "referenced": referenced_views,
        "events": [
            {
                "right_event_id": item.get("right_event_id"),
                "event_type": item.get("event_type"),
                "credential_id": item.get("credential_id"),
                "version": item.get("version"),
                "occurred_at": item.get("occurred_at"),
                "actor_id": item.get("actor_id"),
            }
            for item in right_transfers
        ],
        "usage": usage,
    }

    changes = _aggregate_changes(entries)
    graphs = _cycle_graphs(formula_legs_annotated)

    # Target / debt distinction.
    target_block: Optional[Dict[str, Any]] = None
    if target_amount is not None:
        target_number = _finite(target_amount)
        if target_number is None:
            raise ValueError("target_amount must be finite")
        formula_cash = formula.get("cash_total") if formula.get("status") == "known" else None
        actual_cash = actual.get("cash_total") if actual_state in {"paid", "executed_zero_paid"} else None
        target_block = {
            "amount": target_number,
            "unit": "credit",
            "source": "caller_stated_goal",
            "note": "调用者声明的目标，用于与按式应付/实付对比；不是合约条款，也不是可追索债务。",
            "formula_gap": (target_number - formula_cash) if formula_cash is not None else None,
            "actual_gap": (target_number - actual_cash) if actual_cash is not None else None,
            "formula_gap_basis": "target - formula cash total" if formula_cash is not None else "formula cash total unproven",
            "actual_gap_basis": "target - actual cash total" if actual_cash is not None else "actual cash total unproven",
        }

    # Claims that the evidence supports.
    cash_legs = [leg for leg in formula_legs_annotated if leg["asset_type"] == "CASH"]
    formula_paid_in_full = False
    if executed and formula.get("status") == "known":
        short = formula.get("shortfall_vs_actual")
        if short is not None:
            short_abs = sum(abs(_finite(item.get("quantity")) or 0.0) for item in short.get("by_group") or [])
        else:
            short_abs = float("inf")
        if actual_state in {"paid", "executed_zero_paid"} and short_abs <= 1e-6:
            formula_paid_in_full = True
    claims = {
        "cash_transfer_evidenced": bool(cash_legs),
        "cash_arrived_for": sorted(actual.get("cash_arrived_by", {}).keys()),
        "cash_paid_by": sorted(actual.get("cash_paid_by", {}).keys()),
        "can_claim_money_arrived": bool(cash_legs) and actual_state == "paid",
        "can_claim_rights_transferred": bool(right_legs) and actual_state == "paid",
        "can_claim_right_used": False,
        "right_use_event_present": bool(usage.get("used_events")),
        "can_claim_contract_settled": str(getattr(row, "status", "") or "").upper() == "SETTLED"
        if row is not None
        else False,
        "can_claim_formula_obligation_paid_in_full": bool(formula_paid_in_full),
        "can_claim_still_owed": False,
        "basis": {
            "money": "ledger_entries for this settlement_event_id; absence of a ledger leg means no payment evidence",
            "settlement": "contracts row read at explanation time; SETTLED/runs alone is not payment proof",
            "right_use": "only a USED right_event evidences use; transfer/holding does not",
            "debt": "no debt register or offset relation exists; formula gap is not a debt claim",
        },
    }

    # Unknowns and coverage.
    unknowns: List[Dict[str, Any]] = []

    def add_unknown(code: str, message: str) -> None:
        if not any(item.get("code") == code for item in unknowns):
            unknowns.append({"code": code, "message": message})

    add_unknown(
        "independent_debt_not_modeled",
        "系统没有独立债务、原债余额或冲抵登记；不能从公式缺口/合同状态推断仍欠款。",
    )
    condition_missing_refs = sorted(
        {str(item.get("ref")) for item in condition_unresolved if item.get("ref")}
    )
    formula_missing = sorted(set(formula_missing_refs))
    if condition_missing_refs or formula_missing:
        refs_all = sorted(set(condition_missing_refs) | set(formula_missing))
        add_unknown(
            "variable_reads_not_recorded",
            "历史变量读值未落库："
            + ", ".join(str(r) for r in refs_all)
            + "；解释只给出可由事件结果/执行路径证明的约束与金额，不用当前状态回填。",
        )
    if is_rule and executed and transfer_evidence is None:
        add_unknown(
            "transfer_evidence_not_recorded",
            "旧事件缺少 transfer_evidence；执行时的公式读值、缩放腿与可用量原因只能按账本、"
            "CONTRACT_DEFAULTED 与条款回退推断，无法核对执行记录。",
        )
    default_case = defaulted_event is not None or (
        fill_ratio is not None and fill_ratio < 1.0 - _EPS
    )
    if default_case:
        if default_evidence.get("present"):
            if not default_evidence.get("reason_codes") and not default_evidence.get("policy_causes"):
                add_unknown(
                    "default_reason_not_recorded",
                    "transfer_evidence 存在，但可用量记录均为 ok 且未给出策略原因；违约原因仍不可解释。",
                )
        else:
            add_unknown(
                "default_reason_not_recorded",
                "旧事件缺少 transfer_evidence；CONTRACT_DEFAULTED 只记录 fill_ratio 与 shortfall_by_from，"
                "不记录求值时的可用资金/权利状态，无法区分资金不足、权利不可用或其他输入。",
            )
    for evidence_conflict in evidence_conflicts:
        code = str(evidence_conflict.get("code") or "evidence_conflict")
        add_unknown(code, str(evidence_conflict.get("note") or "执行证据不一致。"))
    if terms_selection.get("status") != "proven":
        add_unknown(
            "terms_version_unverified",
            "无法证目标执行时的条款版本；条件表达式/阈值/静态金额分腿已降级，金额仅按执行路径给出。",
        )
    if row is None:
        add_unknown("contract_record_missing", "合约行缺失；状态、当前条款与触发策略只能依事件附件。")
    if is_rule and terms_proven and not rule_found:
        add_unknown(
            "rule_not_found_in_snapshot",
            f"所选条款快照中找不到规则 {rule_id}；条款与事件可能不匹配。",
        )
    if execution_state in {"evidence_conflict", "executed_zero_paid_unverified", "executed_unknown"}:
        add_unknown(
            "actual_payment_not_fully_proven",
            "执行事件与账本/违约记录不能无矛盾地确定实付；不据此断言已支付金额。",
        )
    if formula.get("status") in {"unknown", "partial", "conflict"}:
        add_unknown(
            "formula_obligation_unproven",
            "公式应付无法由现有证据唯一确定。",
        )
    if referenced_credentials and not usage.get("used_events"):
        add_unknown(
            "right_use_not_evidenced",
            "没有 USED/核销回执；持有或转让权利不等于已经使用或履约。",
        )
    if actor and _norm(actor).startswith("system:"):
        add_unknown(
            "system_actor_identity_not_verifiable",
            "事件只记录 system:* 形式身份；受信任调度上下文没有落入持久化证据，无法从档案复核。",
        )
    if not is_rule and row is not None and current_status_not_settled_defaulted(row):
        add_unknown(
            "settlement_status_unproven",
            "手工结算目标事件之外未找到合约状态证据；状态以读取时合约行为准。",
        )

    terms_ok = terms_selection.get("status") == "proven"
    formula_ok = formula.get("status") in {"known", "not_incurred"}
    actual_ok = actual_state not in {
        "unknown",
        "evidence_conflict",
        "executed_zero_paid_unverified",
    }
    missing: List[str] = []
    if not terms_ok:
        missing.append("terms_version_unverified")
    if not formula_ok:
        missing.append("formula_obligation_unproven")
    if not actual_ok:
        missing.append("actual_payment_not_fully_proven")
    if row is None:
        missing.append("contract_record_missing")
    if is_rule and executed and transfer_evidence is None:
        missing.append("transfer_evidence_not_recorded")
    for evidence_conflict in evidence_conflicts:
        code = str(evidence_conflict.get("code") or "evidence_conflict")
        if code not in missing:
            missing.append(code)
    if default_case and not default_evidence.get("present"):
        missing.append("default_reason_not_recorded")
    degraded = bool(
        (not terms_ok)
        or row is None
        or conflict
        or not actual_ok
        or formula.get("status") == "conflict"
        or evidence_conflicts
        or (is_rule and executed and transfer_evidence is None)
        or (default_case and not default_evidence.get("present"))
    )
    missing_reads = bool(condition_missing_refs) or bool(formula_missing)
    full_historical = bool(
        (not missing_reads)
        and terms_ok
        and row is not None
        and (not default_case or default_evidence.get("present"))
        and not evidence_conflicts
        and actual_state not in {"unknown", "evidence_conflict", "executed_zero_paid_unverified"}
    )
    coverage = {
        "complete": bool((not missing) and not conflict),
        "full_historical_evidence": full_historical,
        "degraded": degraded,
        "missing": missing,
        "notes": (
            ["变量读值未记录；金额由执行路径证明时已标注，不用当前余额回算。"]
            if missing_reads
            else []
        )
        + (
            [
                "执行记录包含条件读值/比较与划拨证据；金额与查因优先使用事件记录，旧事件退回 unknown。"
            ]
            if (condition_evidence is not None or transfer_evidence is not None)
            else []
        )
        + (
            [
                "违约原因与当时可用量来自 transfer_evidence.availability；原件不可核验。"
            ]
            if default_case and default_evidence.get("present")
            else (
                ["违约原因与当时可用量未记录（旧事件缺少 transfer_evidence）。"]
                if default_case
                else []
            )
        )
        + (["条款版本由事件顺序派生，数据库没有原生版本号。"] if terms_ok else []),
    }

    # Recorded claims: never economic evidence.
    recorded_claims: Optional[Dict[str, Any]] = None
    if row is not None:
        memo = None
        memo_source = None
        if isinstance(terms_selection.get("terms"), dict):
            memo = terms_selection["terms"].get("memo")
            memo_source = "selected clause snapshot"
        elif isinstance(timeline.get("current_terms"), dict):
            memo = timeline["current_terms"].get("memo")
            memo_source = "current contract row (unverified at execution time)"
        recorded_claims = {
            "title": getattr(row, "title", None),
            "kind": getattr(row, "kind", None),
            "memo": memo,
            "memo_source": memo_source,
            "note": "标题、类型、备注/备忘录是署名说法或记录文本，不参与金额、条件、控制权和结论；恶意备注不会成为系统事实。",
        }

    # Settlement block.
    current_status = str(getattr(row, "status", "") or "") if row is not None else None
    settlement = {
        "contract_status_current": current_status,
        "status_source": "contracts row read at explanation time (not versioned)",
        "settled": current_status == "SETTLED",
        "defaulted": current_status == "DEFAULTED",
        "fill_ratio": fill_ratio,
        "fill_ratio_source": fill_source,
        "rule_executed_event": _event_summary(target_event) if is_rule else None,
        "settled_event": _event_summary(target_event) if not is_rule and target_event.get("logical_type") == _SETTLED_EVENT else None,
        "defaulted_event": _event_summary(defaulted_event) if defaulted_event is not None else None,
        "note": "合约状态与 runs 本身不证明款项已支付；实付以账本分录为准。run_rules 的成功路径不写 CONTRACT_SETTLED 事件。",
    }
    if is_rule and not executed and current_status in {"SETTLED", "DEFAULTED"}:
        settlement["note"] += " 本次尝试未执行；合约读取时状态可能由其他执行造成，不能归属于本次尝试。"

    execution = {
        "kind": kind,
        "rule_id": rule_id,
        "attempt_index": attempt_index,
        "run_index": run_index,
        "runs_before": runs_before,
        "runs_after": runs_after,
        "evaluated": evaluated,
        "executed": executed,
        "reason": reason,
        "execution_state": execution_state,
        "executed_at": executed_at,
        "event_occurred_at": target_event.get("occurred_at"),
        "commit_order": target_event.get("commit_order"),
        "actor": actor,
    }
    identity = {
        "triggered_by": actor,
        "actor_source": "event.actor_json (recorded actor user_id/agent_id)",
        "actor_is_party": bool(actor and row is not None and _norm(actor) in {_norm(p) for p in getattr(row, "parties", None) or []}),
        "actor_is_creator": bool(actor and row is not None and _norm(actor) == _norm(getattr(row, "creator_id", None))),
        "actor_is_system_label": bool(actor and _norm(actor).startswith("system:")),
        "trigger_action": "run_rules" if is_rule else "settle",
        "authorization_basis": (
            "current trigger_policy + actor membership is inferred; the historical trigger policy is not separately recorded"
        ),
        "note": "受信任系统调度上下文没有持久化；system:* 只能按事件记录身份呈现。",
    }
    timing = {
        "executed_at": executed_at,
        "event_occurred_at": target_event.get("occurred_at"),
        "commit_order": target_event.get("commit_order"),
        "ledger_recorded_at_min": min((entry.get("recorded_at") for entry in entries if entry.get("recorded_at")), default=None),
        "ledger_recorded_at_note": "账本 created_at 是数据库写入墙钟时间，不是经济生效时刻；同一经济时刻内按事件提交顺序（rowid）解释。",
        "as_of": _iso(as_of_dt) if as_of_dt is not None else None,
    }

    target_summary = {
        "contract_id": contract_id,
        "rule_id": rule_id,
        "run_index": run_index,
        "attempt_index": attempt_index,
        "execution_event_id": target_event.get("event_id"),
        "settlement_event_id": settlement_id,
    }
    if selection_extra:
        target_summary.update(selection_extra)

    summary = _execution_summary(
        target_event=target_event,
        execution=execution,
        actual=actual,
        formula=formula,
        settlement=settlement,
        rights=rights,
        target=target_block,
        terms_selection=terms_selection,
        notes=condition.get("notes", []) if isinstance(condition, dict) else [],
    )
    if default_case:
        if default_evidence.get("present"):
            default_sentence = str(default_evidence.get("summary") or "")
            if default_sentence:
                summary += default_sentence
        else:
            summary += (
                "违约原因未记录（旧事件缺少 transfer_evidence；仅记录 fill_ratio 与 shortfall_by_from）。"
            )
    actual["scaled_legs_ledger_matches"] = scaled_reconciliation.get("matches")
    actual["transfer_evidence_present"] = transfer_evidence is not None

    evidence: List[Dict[str, Any]] = []
    if row is not None:
        evidence.append(
            {
                "kind": "contract_record",
                "ref": contract_id,
                "observed": "current read-time row; status/terms/trigger_policy are not versioned snapshots",
            }
        )
    for event in visible_events:
        evidence.append({"kind": "event", **_event_summary(event)})
    for entry in entries:
        evidence.append(
            {
                "kind": "ledger_entry",
                "entry_id": entry["entry_id"],
                "account_id": entry["account_id"],
                "asset_type": entry["asset_type"],
                "symbol": entry["symbol"],
                "delta": entry["delta"],
                "event_id": entry["event_id"],
            }
        )
    for item in right_transfers:
        evidence.append(
            {
                "kind": "right_event",
                "event_id": item.get("right_event_id"),
                "event_type": item.get("event_type"),
                "credential_id": item.get("credential_id"),
                "version": item.get("version"),
                "occurred_at": item.get("occurred_at"),
            }
        )
    for view in referenced_views:
        evidence.append(
            {
                "kind": "right_projection",
                "credential_id": view.get("credential_id"),
                "at": view.get("at"),
                "status": view.get("status"),
                "expired": view.get("expired"),
                "basis": view.get("basis"),
            }
        )

    return {
        "schema": SCHEMA_VERSION,
        "explanation": "contract_execution",
        "audience": "private",
        "observer": str(observer),
        "as_of": _iso(as_of_dt) if as_of_dt is not None else None,
        "status": "ok",
        "summary": summary,
        "target": target_summary,
        "selection": {
            "kind": "rule_execution" if (is_rule and executed) else ("rule_attempt" if is_rule else "manual_settlement"),
            "rule_id": rule_id,
            "run_index": run_index,
            "attempt_index": attempt_index,
            "note": (selection_extra or {}).get("selection_note"),
        },
        "execution": execution,
        "identity": identity,
        "timing": timing,
        "terms": {
            "status": terms_selection.get("status"),
            "version": terms_selection.get("version"),
            "source": terms_selection.get("source"),
            "rule": rule,
            "rule_found": rule_found if is_rule else None,
            "snapshot": _terms_without_memo(terms_selection.get("terms")),
            "candidates": [
                {**candidate, "terms": _terms_without_memo(candidate.get("terms"))}
                for candidate in (terms_selection.get("candidates") or [])
            ],
            "notes": list(terms_selection.get("notes") or []),
            "timeline_status": timeline.get("status"),
            "unlogged_change_detected": timeline.get("unlogged_change_detected"),
        },
        "condition": condition,
        "formula": formula,
        "actual": actual,
        "settlement": settlement,
        "obligations": {
            "known": [
                {
                    "kind": "formula_obligation",
                    "status": formula.get("status"),
                    "cash_total": formula.get("cash_total"),
                    "unit": "credit",
                    "basis": "execution path (full fill / default shortfall / uniform scaling)",
                }
            ]
            if executed
            else [],
            "formula": formula,
            "actual": actual,
            "shortfall": {
                "formula_vs_actual": formula.get("shortfall_vs_actual"),
                "default_event_shortfall": formula.get("shortfall_event"),
            },
            "target": target_block,
            "independent_debt": {
                "status": "unknown",
                "amount": None,
                "claim": "not_asserted",
                "reason": "系统没有独立债务、原债余额或冲抵登记；公式缺口不等于可追索债务，也不据此说仍欠款。",
            },
            "still_owed": {
                "status": "not_determined",
                "amount": None,
                "claim": "not_asserted",
                "reason": "缺少可核验的原债与冲抵关系；不能说仍欠款，也不能说债务已消灭。",
            },
            "unknown": unknowns,
        },
        "rights": rights,
        "changes": changes,
        "graphs": graphs,
        "claims": claims,
        "recorded_claims": recorded_claims,
        "transfer_evidence": {
            "present": transfer_evidence is not None,
            "source": (
                "contract.rule_executed.transfer_evidence"
                if transfer_evidence is not None
                else "not_recorded"
            ),
            "quantity_reads": (
                [dict(item) for item in transfer_evidence.get("quantity_reads") or [] if isinstance(item, dict)]
                if transfer_evidence is not None
                else []
            ),
            "availability": (
                [dict(item) for item in transfer_evidence.get("availability") or [] if isinstance(item, dict)]
                if transfer_evidence is not None
                else []
            ),
            "min_fill_ratio": (
                _finite(transfer_evidence.get("min_fill_ratio"))
                if transfer_evidence is not None
                else None
            ),
            "raw_global_ratio": (
                _finite(transfer_evidence.get("raw_global_ratio"))
                if transfer_evidence is not None
                else None
            ),
            "global_ratio": (
                _finite(transfer_evidence.get("global_ratio"))
                if transfer_evidence is not None
                else None
            ),
            "fill_ratio": fill_ratio,
            "right_indivisible": (
                bool(transfer_evidence.get("right_indivisible"))
                if transfer_evidence is not None
                else None
            ),
            "shortfall_by_from": (
                transfer_evidence.get("shortfall_by_from")
                if transfer_evidence is not None
                else {}
            )
            or {},
            "scaled_legs": (
                [dict(item) for item in transfer_evidence.get("scaled_legs") or [] if isinstance(item, dict)]
                if transfer_evidence is not None
                else []
            ),
            "scaled_ledger_reconciliation": scaled_reconciliation,
            "formula_reads_by_spec": formula_reads_per_spec,
            "note": (
                "以下字段来自事件执行时的 transfer_evidence；公式应付取 quantity_reads/availability.required，"
                "scaled_legs 为缩放后待划拨腿并须与账本分录逐腿对平，实付仍以账本为准。"
                if transfer_evidence is not None
                else "旧事件没有 transfer_evidence；公式/缩放/违约原因按账本与（如存在的）CONTRACT_DEFAULTED 回退，"
                "执行时的读值与缩放腿不可考。"
            ),
        },
        "default_evidence": default_evidence,
        "evidence_conflicts": evidence_conflicts,
        "unknowns": unknowns,
        "evidence": evidence,
        "coverage": coverage,
    }


def current_status_not_settled_defaulted(row: Any) -> bool:
    status = str(getattr(row, "status", "") or "").upper()
    return status not in {"SETTLED", "DEFAULTED"}


# ---------------------------------------------------------------------------
# Target selection and negative ("no receipt") envelopes
# ---------------------------------------------------------------------------


def _select_execution_target(
    *,
    contract_id: str,
    events: Sequence[Dict[str, Any]],
    visible_events: Sequence[Dict[str, Any]],
    rule_id: Optional[str],
    run_index: Optional[int],
    execution_event_id: Optional[str],
    settlement_event_id: Optional[str],
) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    if run_index is not None and (not isinstance(run_index, int) or isinstance(run_index, bool) or run_index < 1):
        raise ValueError("run_index must be a positive integer")
    if execution_event_id:
        matches = [event for event in visible_events if event.get("event_id") == execution_event_id]
        if not matches:
            return None, {"status": "no_receipt", "selection_note": "execution_event_id not visible at cutoff"}
        target = matches[0]
        if target.get("logical_type") not in {_RULE_EVENT, _SETTLED_EVENT, _DEFAULTED_EVENT}:
            return None, {"status": "no_receipt", "selection_note": "event is not a rule/settlement receipt"}
        return target, {"selection_note": "selected by execution_event_id"}

    if settlement_event_id:
        matches = [
            event
            for event in visible_events
            if event.get("logical_type") in {_RULE_EVENT, _SETTLED_EVENT, _DEFAULTED_EVENT}
            and str((event.get("payload") or {}).get("settlement_event_id") or "") == str(settlement_event_id)
        ]
        if not matches:
            return None, {"status": "no_receipt", "selection_note": "settlement_event_id not visible at cutoff"}
        rules = sorted([e for e in matches if e["logical_type"] == _RULE_EVENT], key=_event_order)
        settled = sorted([e for e in matches if e["logical_type"] == _SETTLED_EVENT], key=_event_order)
        defaulted = sorted([e for e in matches if e["logical_type"] == _DEFAULTED_EVENT], key=_event_order)
        target = (rules or settled or defaulted)[0]
        return target, {
            "selection_note": "selected by settlement_event_id",
            "settlement_event_id": str(settlement_event_id),
        }

    if rule_id:
        rule_events = sorted(
            [
                event
                for event in visible_events
                if event.get("logical_type") == _RULE_EVENT
                and str((event.get("payload") or {}).get("rule_id") or "") == str(rule_id)
            ],
            key=_event_order,
        )
        executed = [event for event in rule_events if (event.get("payload") or {}).get("executed") is True]
        if run_index is not None:
            if run_index > len(executed):
                return None, {"status": "no_receipt", "selection_note": "run_index not visible at cutoff"}
            return executed[run_index - 1], {"selection_note": "selected by rule_id+run_index"}
        if len(executed) == 1:
            return executed[0], {"selection_note": "only one executed run for this rule"}
        if len(executed) > 1:
            candidates = [
                {
                    "rule_id": rule_id,
                    "run_index": index + 1,
                    "execution_event_id": event.get("event_id"),
                    "executed_at": (event.get("payload") or {}).get("executed_at") or event.get("occurred_at"),
                }
                for index, event in enumerate(executed)
            ]
            return None, {
                "status": "selection_required",
                "candidates": candidates,
                "selection_note": "multiple executed runs; specify run_index or execution_event_id",
            }
        if rule_events:
            return rule_events[-1], {
                "selection_note": "no executed run at cutoff; selected the latest non-executed rule attempt"
            }
        return None, {"status": "no_receipt", "selection_note": "no rule receipt at cutoff"}

    # No explicit selector: find all execution-like receipts.
    candidates_events: List[Dict[str, Any]] = []
    rule_receipts = sorted(
        [event for event in visible_events if event.get("logical_type") == _RULE_EVENT],
        key=_event_order,
    )
    candidates_events.extend(rule_receipts)
    rule_settlement_ids = {
        str((event.get("payload") or {}).get("settlement_event_id") or "")
        for event in rule_receipts
        if (event.get("payload") or {}).get("settlement_event_id")
    }
    manual_receipts = sorted(
        [
            event
            for event in visible_events
            if event.get("logical_type") == _SETTLED_EVENT
            and str((event.get("payload") or {}).get("settlement_event_id") or "") not in rule_settlement_ids
        ],
        key=_event_order,
    )
    candidates_events.extend(manual_receipts)
    if not candidates_events:
        return None, {"status": "no_receipt", "selection_note": "no execution or settlement receipt at cutoff"}
    if len(candidates_events) == 1:
        return candidates_events[0], {"selection_note": "only one receipt at cutoff"}
    candidates = []
    for event in candidates_events:
        payload = event.get("payload") or {}
        if event["logical_type"] == _RULE_EVENT:
            candidates.append(
                {
                    "kind": "rule",
                    "rule_id": payload.get("rule_id"),
                    "execution_event_id": event.get("event_id"),
                    "executed": bool(payload.get("executed")),
                    "executed_at": payload.get("executed_at") or event.get("occurred_at"),
                }
            )
        else:
            candidates.append(
                {
                    "kind": "manual_settlement",
                    "execution_event_id": event.get("event_id"),
                    "settlement_event_id": payload.get("settlement_event_id"),
                    "executed_at": payload.get("settled_at") or event.get("occurred_at"),
                }
            )
    return None, {
        "status": "selection_required",
        "candidates": candidates,
        "selection_note": "multiple receipts; specify rule_id/run_index/execution_event_id/settlement_event_id",
    }


def _no_receipt_envelope(
    *,
    explanation: str,
    observer: Any,
    contract_id: str,
    row: Any,
    events: Sequence[Dict[str, Any]],
    as_of_dt: Optional[datetime],
    target_request: Dict[str, Any],
    selection_note: Optional[str] = None,
) -> Dict[str, Any]:
    visible_events = [event for event in events if _is_visible(event, as_of_dt)]
    current_status = str(getattr(row, "status", "") or "") if row is not None else None
    unknowns = [
        {
            "code": "no_execution_receipt",
            "message": "截止点前没有找到所选规则的执行/结算回执；无回执不能证明已支付，也不能区分未到期、条件不成立、未授权或证据缺失。",
        },
        {
            "code": "independent_debt_not_modeled",
            "message": "系统没有独立债务、原债余额或冲抵登记；不能从公式缺口/合同状态推断仍欠款。",
        },
    ]
    return {
        "schema": SCHEMA_VERSION,
        "explanation": explanation,
        "audience": "private",
        "observer": str(observer),
        "as_of": _iso(as_of_dt) if as_of_dt is not None else None,
        "status": "no_receipt",
        "summary": (
            "截止点前没有找到可解释的执行/结算回执；不能据此证明已支付，也不能据此断言条件不成立或未到期。"
            "调度跳过不会写入逐笔事件（设计 14 §2）。"
            + (f"（{selection_note}）" if selection_note else "")
        ),
        "target": dict(target_request),
        "selection": {"kind": "no_receipt", "note": selection_note},
        "execution": None,
        "identity": {"triggered_by": None, "trigger_action": None, "note": "没有可解释的触发事件。"},
        "timing": {"as_of": _iso(as_of_dt) if as_of_dt is not None else None},
        "terms": {"status": "not_selected", "note": "没有执行回执，未选择具体条款版本。"},
        "condition": {
            "expression": None,
            "expression_status": "not_evaluated",
            "result": None,
            "result_basis": "no receipt",
            "read_refs": [],
            "readings": [],
            "read_constraints": [],
            "comparisons": [],
            "unresolved": [],
            "consistency": "unknown",
            "notes": ["没有求值；未求值的分支不补读变量。"],
        },
        "formula": {
            "status": "not_incurred",
            "source": "no_execution_receipt",
            "cash_total": None,
            "by_asset": {},
            "by_group": [],
            "legs": [],
            "shortfall_vs_actual": None,
            "shortfall_event": None,
            "fill_ratio": None,
            "fill_ratio_source": None,
            "notes": ["没有执行回执；不把条款金额当作已成立应付。"],
        },
        "actual": {
            "state": "no_receipt_observed",
            "proven_zero": False,
            "conflict": False,
            "cash_total": 0.0,
            "legs": [],
            "leg_count": 0,
            "by_asset_type": {},
            "cash_arrived_by": {},
            "cash_paid_by": {},
            "entry_count": 0,
            "unpaired_entries": [],
            "notes": ["不存在可归因于此规则/结算的实付分录；不认定零额公式，也不认定款项已支付。"],
        },
        "settlement": {
            "contract_status_current": current_status,
            "status_source": "contracts row read at explanation time (not versioned)",
            "settled": current_status == "SETTLED",
            "defaulted": current_status == "DEFAULTED",
            "fill_ratio": None,
            "fill_ratio_source": None,
            "defaulted_event": None,
            "note": "无本次执行回执；读取时的合约状态不能归属于某次尝试。",
        },
        "obligations": {
            "known": [],
            "formula": None,
            "actual": None,
            "shortfall": {"formula_vs_actual": None, "default_event_shortfall": None},
            "target": None,
            "independent_debt": {
                "status": "unknown",
                "amount": None,
                "claim": "not_asserted",
                "reason": "系统没有独立债务、原债余额或冲抵登记；不能从公式缺口/合同状态推断仍欠款。",
            },
            "still_owed": {"status": "not_determined", "amount": None, "claim": "not_asserted"},
            "unknown": unknowns,
        },
        "rights": _empty_rights(),
        "changes": [],
        "graphs": {"by_asset": [], "complete": True, "note": "没有实付分录，无环可检。"},
        "claims": {
            "can_claim_money_arrived": False,
            "cash_arrived_for": [],
            "cash_paid_by": [],
            "can_claim_rights_transferred": False,
            "can_claim_right_used": False,
            "can_claim_contract_settled": current_status == "SETTLED" if row is not None else False,
            "can_claim_formula_obligation_paid_in_full": False,
            "can_claim_still_owed": False,
            "basis": "no execution receipt at the knowledge cutoff",
        },
        "recorded_claims": (
            {
                "title": getattr(row, "title", None),
                "kind": getattr(row, "kind", None),
                "note": "标题与类型仅为署名说法，不参与经济结论。",
            }
            if row is not None
            else None
        ),
        "unknowns": unknowns,
        "evidence": (
            [
                {
                    "kind": "contract_record",
                    "ref": contract_id,
                    "observed": "current read-time row",
                }
            ]
            if row is not None
            else []
        )
        + [{"kind": "event", **_event_summary(event)} for event in visible_events],
        "coverage": {
            "complete": False,
            "full_historical_evidence": False,
            "degraded": True,
            "missing": ["no_execution_receipt"],
            "notes": [
                "调度跳过不写逐笔事件；无回执不是付款为零的证明，也不是条件不成立的证明。"
            ],
        },
    }


def _selection_required_envelope(
    *,
    explanation: str,
    observer: Any,
    contract_id: str,
    as_of_dt: Optional[datetime],
    candidates: Sequence[Dict[str, Any]],
    note: Optional[str] = None,
) -> Dict[str, Any]:
    return {
        "schema": SCHEMA_VERSION,
        "explanation": explanation,
        "audience": "private",
        "observer": str(observer),
        "as_of": _iso(as_of_dt) if as_of_dt is not None else None,
        "status": "selection_required",
        "summary": (
            "存在多条执行/结算回执，无法用单个简述覆盖；请用 rule_id+run_index、"
            "execution_event_id 或 settlement_event_id 指定要解释的一笔。"
            + (f"（{note}）" if note else "")
        ),
        "target": {"contract_id": contract_id},
        "candidates": list(candidates),
        "changes": [],
        "rights": _empty_rights(),
        "obligations": {
            "known": [],
            "unknown": [{"code": "selection_required", "message": "需要指定具体执行/结算回执。"}],
            "independent_debt": {
                "status": "unknown",
                "amount": None,
                "claim": "not_asserted",
            },
        },
        "unknowns": [{"code": "selection_required", "message": "未指定具体回执；未汇总，避免把多笔混为一笔。"}],
        "evidence": [],
        "coverage": {
            "complete": False,
            "full_historical_evidence": False,
            "degraded": False,
            "missing": ["selection"],
            "notes": ["只列出截止点前可见的候选回执；没有读取未来事件。"],
        },
        "claims": {
            "can_claim_money_arrived": False,
            "can_claim_rights_transferred": False,
            "can_claim_right_used": False,
            "can_claim_still_owed": False,
        },
    }


def explain_contract_execution(
    contract_id: str,
    *,
    observer: str,
    rule_id: Optional[str] = None,
    run_index: Optional[int] = None,
    execution_event_id: Optional[str] = None,
    settlement_event_id: Optional[str] = None,
    as_of: Any = None,
    target_amount: Optional[float] = None,
    audience: str = "private",
) -> Dict[str, Any]:
    """Explain one rule execution / settlement receipt.

    Target selection: ``execution_event_id``, ``settlement_event_id``,
    ``rule_id`` + ``run_index`` (1-based among *executed* runs), or the only
    visible receipt.  ``as_of`` is the knowledge cutoff (inclusive, economic
    time).  The function never reads the current account balance to reconstruct
    a historical condition or formula.
    """

    explanation = "contract_execution"
    if audience != "private":
        return _public_redaction(explanation, as_of=as_of)
    if as_of is not None and _parse_dt(as_of) is None:
        raise ValueError("invalid as_of")
    as_of_dt = _parse_dt(as_of) if as_of is not None else None
    contract_id = str(contract_id or "").strip()
    row, events = _contract_context(contract_id)
    if not contract_id or (row is None and not events):
        return _denial(explanation, observer, as_of=as_of_dt)
    if not _contract_authorised(observer, row, events):
        return _denial(explanation, observer, as_of=as_of_dt)
    visible_events = [event for event in events if _is_visible(event, as_of_dt)]
    target_event, extra = _select_execution_target(
        contract_id=contract_id,
        events=events,
        visible_events=visible_events,
        rule_id=rule_id,
        run_index=run_index,
        execution_event_id=execution_event_id,
        settlement_event_id=settlement_event_id,
    )
    target_request = {
        "contract_id": contract_id,
        "rule_id": rule_id,
        "run_index": run_index,
        "execution_event_id": execution_event_id,
        "settlement_event_id": settlement_event_id,
    }
    if target_event is None:
        if extra.get("status") == "selection_required":
            return _selection_required_envelope(
                explanation=explanation,
                observer=observer,
                contract_id=contract_id,
                as_of_dt=as_of_dt,
                candidates=extra.get("candidates") or [],
                note=extra.get("selection_note"),
            )
        return _no_receipt_envelope(
            explanation=explanation,
            observer=observer,
            contract_id=contract_id,
            row=row,
            events=events,
            as_of_dt=as_of_dt,
            target_request=target_request,
            selection_note=extra.get("selection_note"),
        )
    reference_now = as_of_dt or economic_now()
    return _build_execution(
        contract_id=contract_id,
        row=row,
        events=events,
        target_event=target_event,
        as_of_dt=as_of_dt,
        reference_now=reference_now,
        observer=observer,
        target_amount=target_amount,
        selection_extra=extra,
    )


def _compact_execution(result: Dict[str, Any]) -> Dict[str, Any]:
    execution = result.get("execution") or {}
    actual = result.get("actual") or {}
    formula = result.get("formula") or {}
    settlement = result.get("settlement") or {}
    return {
        "selection": result.get("selection"),
        "execution": execution,
        "actual": {
            "state": actual.get("state"),
            "cash_total": actual.get("cash_total"),
            "leg_count": actual.get("leg_count"),
            "cash_arrived_for": sorted((actual.get("cash_arrived_by") or {}).keys()),
            "cash_paid_by": sorted((actual.get("cash_paid_by") or {}).keys()),
        },
        "formula": {
            "status": formula.get("status"),
            "cash_total": formula.get("cash_total"),
            "fill_ratio": formula.get("fill_ratio"),
            "fill_state": formula.get("fill_state"),
        },
        "settlement": {
            "contract_status_current": settlement.get("contract_status_current"),
            "defaulted": settlement.get("defaulted"),
            "fill_ratio": settlement.get("fill_ratio"),
        },
        "terms": {
            "status": (result.get("terms") or {}).get("status"),
            "version": (result.get("terms") or {}).get("version"),
        },
        "claims": {
            "can_claim_money_arrived": (result.get("claims") or {}).get("can_claim_money_arrived"),
            "can_claim_rights_transferred": (result.get("claims") or {}).get("can_claim_rights_transferred"),
            "can_claim_formula_obligation_paid_in_full": (result.get("claims") or {}).get(
                "can_claim_formula_obligation_paid_in_full"
            ),
        },
    }


def _control_brief(next_decision: Optional[Dict[str, Any]]) -> str:
    if not next_decision:
        return "没有待执行规则；控制权证据显示当前已无未耗尽规则。"
    trigger = next_decision.get("trigger") or {}
    eligible_actors = trigger.get("eligible_manual_actors")
    actors_text = (
        "、".join(eligible_actors) if eligible_actors else "无手工触发者"
    )
    if trigger.get("scheduler_can_trigger"):
        actors_text += "（系统调度器亦可）"
    window = next_decision.get("control_window") or {}
    parts = [
        f"待执行规则 {next_decision.get('rule_id')}：可触发者为 {actors_text}；"
        f"最早可执行时点 {next_decision.get('eligible_at') or '未知'}；"
        f"到期窗口状态 {window.get('status') or '未知'}。"
    ]
    predicted = next_decision.get("predicted_if_triggered_now")
    if predicted:
        parts.append(
            "按截止点权利状态且其他条件不变，触发该规则会因权利不可用而整组原子违约（仅为当前状态投影，未执行）。"
        )
    return "".join(parts)


def explain_contract(
    contract_id: str,
    *,
    observer: str,
    as_of: Any = None,
    audience: str = "private",
) -> Dict[str, Any]:
    """Contract-level receipts, rights, obligations, control and coverage.

    Pending rules are reported as *conditional* clauses (with trigger actors,
    earliest eligible time and right-expiry window) and are never counted as
    established payables or paid amounts.
    """

    explanation = "contract"
    if audience != "private":
        return _public_redaction(explanation, as_of=as_of)
    if as_of is not None and _parse_dt(as_of) is None:
        raise ValueError("invalid as_of")
    as_of_dt = _parse_dt(as_of) if as_of is not None else None
    contract_id = str(contract_id or "").strip()
    row, events = _contract_context(contract_id)
    if not contract_id or (row is None and not events):
        return _denial(explanation, observer, as_of=as_of_dt)
    if not _contract_authorised(observer, row, events):
        return _denial(explanation, observer, as_of=as_of_dt)
    reference_now = as_of_dt or economic_now()
    visible_events = [event for event in events if _is_visible(event, as_of_dt)]

    timeline = _build_terms_timeline(contract_id, row, events)
    pending_terms = _select_terms_for_time(
        timeline, as_of=as_of_dt, visible_events=visible_events
    )
    pending, pending_notes = _pending_rules(
        contract_id=contract_id,
        row=row,
        events=visible_events,
        all_events_loader=_load_all_events,
        terms_selection=pending_terms,
        reference_now=reference_now,
        cutoff=as_of_dt,
    )

    # Targets: all visible rule receipts plus manual settlement events.
    targets: List[Dict[str, Any]] = []
    for event in visible_events:
        if event.get("logical_type") == _RULE_EVENT:
            targets.append(event)
    seen_settlements: set = set()
    for event in visible_events:
        if event.get("logical_type") == _RULE_EVENT:
            sid = str((event.get("payload") or {}).get("settlement_event_id") or "")
            if sid:
                seen_settlements.add(sid)
    for event in visible_events:
        if event.get("logical_type") == _SETTLED_EVENT:
            sid = str((event.get("payload") or {}).get("settlement_event_id") or "")
            if sid and sid in seen_settlements:
                continue
            targets.append(event)
    targets.sort(key=_event_order)

    results: List[Dict[str, Any]] = []
    for target in targets:
        results.append(
            _build_execution(
                contract_id=contract_id,
                row=row,
                events=events,
                target_event=target,
                as_of_dt=as_of_dt,
                reference_now=reference_now,
                observer=observer,
                target_amount=None,
                selection_extra=None,
            )
        )

    executions = [_compact_execution(result) for result in results]
    executed_count = sum(1 for item in executions if item["execution"].get("executed"))
    attempt_count = len(executions)
    actual_cash_total = sum(float(item["actual"].get("cash_total") or 0.0) for item in executions)
    actual_by_asset: Dict[str, float] = defaultdict(float)
    net_changes: Dict[Tuple[str, str, str], float] = defaultdict(float)
    for result in results:
        for asset, quantity in (result.get("actual", {}).get("by_asset_type") or {}).items():
            actual_by_asset[asset] += float(quantity)
        for change in result.get("changes") or []:
            net_changes[(change["account"], change["asset_type"], change["symbol"])] += float(
                change["delta"]
            )
    net_changes_list = [
        {
            "account": account,
            "asset_type": asset_type,
            "symbol": symbol,
            "delta": delta,
            "unit": _unit_for(asset_type),
        }
        for (account, asset_type, symbol), delta in sorted(net_changes.items())
    ]

    # Aggregate rights across executions.
    transfer_views: List[Dict[str, Any]] = []
    referenced_ids: set = set()
    used_events: List[Dict[str, Any]] = []
    status_events: List[Dict[str, Any]] = []
    for result in results:
        rights = result.get("rights") or {}
        transfer_views.extend(rights.get("transfers") or [])
        for view in rights.get("referenced") or []:
            if view.get("credential_id"):
                referenced_ids.add(str(view["credential_id"]))
        usage = rights.get("usage") or {}
        used_events.extend(usage.get("used_events") or [])
        status_events.extend(usage.get("status_events") or [])
    for item in executions:
        pass
    # Include credentials referenced by pending rules / current terms too.
    for rule in (pending_terms.get("terms") or {}).get("rules", []) if isinstance(pending_terms.get("terms"), dict) else []:
        if not isinstance(rule, dict):
            continue
        for spec in _extract_transfer_specs(rule):
            if spec.get("asset_type") == "RIGHT" and spec.get("symbol"):
                referenced_ids.add(str(spec["symbol"]))
    referenced_views = [
        _right_projection_at(credential_id, reference_now) for credential_id in sorted(referenced_ids)
    ]
    # Deduplicate usage events by id.
    def dedupe(items: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
        seen = set()
        out = []
        for item in items:
            key = (item.get("event_id"), item.get("credential_id"), item.get("event_type"))
            if key in seen:
                continue
            seen.add(key)
            out.append(item)
        return out

    rights_block = {
        "transfers": transfer_views,
        "referenced": referenced_views,
        "events": [
            {
                "right_event_id": item.get("right_event_id"),
                "event_type": item.get("event_type"),
                "credential_id": item.get("credential_id"),
                "version": item.get("version"),
                "occurred_at": item.get("occurred_at"),
                "actor_id": item.get("actor_id"),
            }
            for item in transfer_views
        ],
        "usage": {
            "used_events": dedupe(used_events),
            "status_events": dedupe(status_events),
            "attributed_to_this_execution": False,
            "note": "权利是否被实际使用（核销）以 USED 事件为准；仅持有或转让不构成使用/履约证据。",
        },
    }

    # Control / pending obligations.
    pending_sorted = sorted(
        pending,
        key=lambda item: (
            item.get("eligible_at") is None,
            item.get("eligible_at") or "",
            str(item.get("rule_id") or ""),
        ),
    )
    next_decision = pending_sorted[0] if pending_sorted else None
    if pending_terms.get("status") != "proven":
        control_status = "unknown"
    elif pending:
        control_status = "pending_rules"
    else:
        control_status = "no_pending_rules"
    control = {
        "status": control_status,
        "pending_rule_count": len(pending),
        "next_decision": next_decision,
        "pending_rules": pending,
        "contract_status_current": str(getattr(row, "status", "") or "") if row is not None else None,
        "trigger_policy_source": (
            "current contract trigger_policy normalized with engine defaults; historical policy versions are not separately recorded"
        ),
        "note": (
            "待执行规则是附条件条款，不是已成立应付；控制权依当前触发策略重建，"
            "到期窗口依权利 expires_at 的只读投影。"
        ),
    }

    # Aggregate claims.
    cash_arrived_for = sorted(
        {
            account
            for item in executions
            for account in (item["actual"].get("cash_arrived_for") or [])
        }
    )
    claims = {
        "can_claim_money_arrived": bool(cash_arrived_for),
        "cash_arrived_for": cash_arrived_for,
        "can_claim_rights_transferred": bool(transfer_views),
        "can_claim_right_used": False,
        "right_use_event_present": bool(rights_block["usage"].get("used_events")),
        "can_claim_contract_settled": str(getattr(row, "status", "") or "").upper() == "SETTLED"
        if row is not None
        else False,
        "can_claim_formula_obligation_paid_in_full": all(
            bool(item["claims"].get("can_claim_formula_obligation_paid_in_full"))
            for item in executions
        )
        if executions
        else False,
        "can_claim_still_owed": False,
        "basis": "aggregated from per-receipt ledger evidence; pending rules are not counted as paid or owed",
    }

    # Unknowns / coverage.
    unknowns: List[Dict[str, Any]] = []

    def add_unknown(code: str, message: str) -> None:
        if not any(item.get("code") == code for item in unknowns):
            unknowns.append({"code": code, "message": message})

    add_unknown(
        "independent_debt_not_modeled",
        "系统没有独立债务、原债余额或冲抵登记；合同状态、runs 与公式缺口都不等于可追索债务。",
    )
    if pending_terms.get("status") != "proven":
        add_unknown(
            "terms_version_unverified",
            "无法证明截止点时的条款版本；待执行规则的控制权/金额/条件只能按候选版本参考，未据此断言。",
        )
    if row is None:
        add_unknown("contract_record_missing", "合约行缺失；状态、触发策略与当前条款只能依事件附件。")
    if not executions:
        add_unknown(
            "no_execution_receipt",
            "未发现执行回执；不能证明已支付，也不能区分未到期、条件不成立、未授权或证据缺失；调度跳过不写事件。",
        )
    for result in results:
        for item in result.get("unknowns") or []:
            code = str(item.get("code") or "")
            if code == "independent_debt_not_modeled":
                continue
            if code == "terms_version_unverified" and pending_terms.get("status") == "proven":
                # A historical execution may have a degraded version even when
                # the pending version is proven; keep the execution-level note.
                pass
            add_unknown(code, str(item.get("message") or ""))
    if referenced_ids and not rights_block["usage"].get("used_events"):
        add_unknown(
            "right_use_not_evidenced",
            "没有 USED/核销回执；持有或转让权利不等于已经使用或履约。",
        )
    if not pending and control_status == "no_pending_rules":
        # Informational, not an unknown gap.
        pass

    missing: List[str] = []
    for item in results:
        for code in (item.get("coverage") or {}).get("missing") or []:
            if code not in missing:
                missing.append(code)
    if pending_terms.get("status") != "proven":
        missing.append("terms_version_unverified")
    if row is None:
        missing.append("contract_record_missing")
    missing = sorted(set(missing))
    degraded = bool(
        row is None
        or pending_terms.get("status") != "proven"
        or any((item.get("coverage") or {}).get("degraded") for item in results)
    )
    full_historical = bool(
        row is not None
        and pending_terms.get("status") == "proven"
        and all((item.get("coverage") or {}).get("full_historical_evidence") for item in results)
    )
    coverage = {
        "complete": bool((not missing) and not degraded and all((item.get("coverage") or {}).get("complete") for item in results)),
        "full_historical_evidence": full_historical,
        "degraded": degraded,
        "missing": missing,
        "notes": list(pending_notes)
        + [
            "聚合只对每个 settlement_event_id 的账本分录求和一次；同额多腿按键与事件分别保留。",
            "READ-ONLY: no writes to accounts, ledge, contracts, rights, events or game clock.",
        ],
    }

    # Evidence: row + visible events + execution ledger/right evidence (dedup).
    evidence: List[Dict[str, Any]] = []
    if row is not None:
        evidence.append(
            {
                "kind": "contract_record",
                "ref": contract_id,
                "observed": "current read-time row; status/terms/trigger_policy are not versioned snapshots",
            }
        )
    for event in visible_events:
        evidence.append({"kind": "event", **_event_summary(event)})
    seen_evidence: set = set()
    for result in results:
        for item in result.get("evidence") or []:
            if item.get("kind") == "event":
                continue
            key = (
                item.get("kind"),
                item.get("entry_id") or item.get("event_id") or item.get("credential_id"),
            )
            if key in seen_evidence:
                continue
            seen_evidence.add(key)
            evidence.append(item)

    # Summary.
    status_current = str(getattr(row, "status", "") or "") if row is not None else "unknown"
    parts: List[str] = []
    if not executions:
        parts.append(
            "未发现执行回执；不能证明已发生支付，也不能据此断言条件不成立或未到期"
            "（调度跳过不写逐笔事件）。"
        )
    else:
        parts.append(
            f"共 {attempt_count} 条规则/结算回执，其中 {executed_count} 次已执行；"
            f"实际支付合计（现金）{_fmt(actual_cash_total)} 信用点。"
        )
        if attempt_count > executed_count:
            parts.append(f"另有 {attempt_count - executed_count} 条未执行回执（重试/调度跳过/条件不成立），不计入 runs。")
        if any(
            item["actual"].get("state") not in {"paid", "executed_zero_paid", "not_attempted"}
            for item in executions
        ):
            parts.append("部分回执的实付证据不完整或冲突，详见各回执与未知项。")
    parts.append(f"合约读取时状态：{status_current}；状态与 runs 本身不证明款项已支付。")
    parts.append(_control_brief(next_decision))
    if transfer_views:
        parts.append(
            "权利转移 "
            + str(len(transfer_views))
            + " 次；"
            + ("未见 USED/核销回执，不能认定已使用/已履约。" if not rights_block["usage"].get("used_events") else "存在 USED 事件，但不能仅凭时间邻近归属于本次交易。")
        )
    if not pending and control_status == "no_pending_rules":
        parts.append("没有待执行规则。")
    summary = "".join(parts)

    recorded_claims: Optional[Dict[str, Any]] = None
    if row is not None:
        memo_terms = pending_terms.get("terms") if isinstance(pending_terms.get("terms"), dict) else timeline.get("current_terms")
        recorded_claims = {
            "title": getattr(row, "title", None),
            "kind": getattr(row, "kind", None),
            "memo": memo_terms.get("memo") if isinstance(memo_terms, dict) else None,
            "note": "标题、类型、备注/备忘录是署名说法或记录文本，不参与金额、条件、控制权和结论；恶意备注不会成为系统事实。",
        }

    version_rows = []
    for snapshot in timeline.get("snapshots") or []:
        if as_of_dt is not None:
            effective_dt = _parse_dt(snapshot.get("effective_at"))
            if effective_dt is None or effective_dt > as_of_dt:
                continue
        version_rows.append(
            {
                "version": snapshot.get("version"),
                "source": snapshot.get("source"),
                "source_event_id": snapshot.get("source_event_id"),
                "approval_event_id": snapshot.get("approval_event_id"),
                "effective_at": snapshot.get("effective_at"),
                "terms_sha": snapshot.get("terms_sha"),
            }
        )
    terms_block = {
        "timeline_status": timeline.get("status"),
        "selected": {
            "status": pending_terms.get("status"),
            "version": pending_terms.get("version"),
            "source": pending_terms.get("source"),
            "terms": _terms_without_memo(pending_terms.get("terms")),
            "candidates": [
                {**candidate, "terms": _terms_without_memo(candidate.get("terms"))}
                for candidate in (pending_terms.get("candidates") or [])
            ],
            "notes": pending_terms.get("notes") or [],
        },
        "versions": version_rows,
        "unlogged_change_detected": timeline.get("unlogged_change_detected"),
        "pending_amendments": timeline.get("pending_amendments") or [],
        "notes": timeline.get("notes") or [],
    }

    return {
        "schema": SCHEMA_VERSION,
        "explanation": "contract",
        "audience": "private",
        "observer": str(observer),
        "as_of": _iso(as_of_dt) if as_of_dt is not None else None,
        "status": "ok",
        "summary": summary,
        "target": {"contract_id": contract_id},
        "terms": terms_block,
        "executions": executions,
        "executed_count": executed_count,
        "attempt_count": attempt_count,
        "actual_totals": {
            "cash_total": actual_cash_total,
            "by_asset_type": dict(sorted(actual_by_asset.items())),
            "unit": "credit",
        },
        "net_changes": net_changes_list,
        "rights": rights_block,
        "pending_rules": pending,
        "control": control,
        "obligations": {
            "known": [
                {
                    "kind": "executed_actual_payment",
                    "cash_total": actual_cash_total,
                    "unit": "credit",
                    "note": "仅来自已提交账本分录；不是利润或债务清偿结论。",
                }
            ]
            if executions
            else [],
            "pending_rules": pending,
            "guarantees": {
                "status": "unknown",
                "reason": "系统没有担保/抵押/或有承诺模型；不从条款文字或标题推断。",
            },
            "independent_debt": {
                "status": "unknown",
                "amount": None,
                "claim": "not_asserted",
                "reason": "系统没有独立债务、原债余额或冲抵登记；不能从公式缺口/合同状态推断仍欠款。",
            },
            "still_owed": {
                "status": "not_determined",
                "amount": None,
                "claim": "not_asserted",
            },
            "unknown": [
                item
                for item in unknowns
                if item.get("code") in {"independent_debt_not_modeled", "terms_version_unverified", "contract_record_missing"}
            ],
        },
        "claims": claims,
        "recorded_claims": recorded_claims,
        "unknowns": unknowns,
        "evidence": evidence,
        "coverage": coverage,
    }


def explain_settlement_event(
    settlement_event_id: str,
    *,
    observer: str,
    as_of: Any = None,
    audience: str = "private",
) -> Dict[str, Any]:
    """Explain a settlement by its ledger event id.

    If the contract row is readable and the observer is a contract party, this
    delegates to the full execution explanation.  Otherwise it falls back to
    *cash/right facts only* for the observer's own legs; terms, formula and
    control stay explicitly unknown.  This is the archive-degradation path:
    deleting the control evidence must not erase what the ledger proves.
    """

    explanation = "settlement_event"
    if audience != "private":
        return _public_redaction(explanation, as_of=as_of)
    if as_of is not None and _parse_dt(as_of) is None:
        raise ValueError("invalid as_of")
    as_of_dt = _parse_dt(as_of) if as_of is not None else None
    event_id = str(settlement_event_id or "").strip()
    if not event_id:
        return _denial(explanation, observer, as_of=as_of_dt)
    all_events = _load_all_events()
    matching = [
        event
        for event in all_events
        if event.get("logical_type") in {_RULE_EVENT, _SETTLED_EVENT, _DEFAULTED_EVENT}
        and str((event.get("payload") or {}).get("settlement_event_id") or "") == event_id
        and _is_visible(event, as_of_dt)
    ]
    matching.sort(key=_event_order)
    contract_ids = {str(event.get("contract_id") or "") for event in matching if event.get("contract_id")}
    obs = _norm(observer)
    for cid in sorted(contract_ids):
        row, events = _contract_context(cid)
        if row is not None and _contract_authorised(observer, row, events):
            return explain_contract_execution(
                cid,
                observer=observer,
                settlement_event_id=event_id,
                as_of=as_of,
                audience="private",
            )

    # Limited / fallback view: only facts involving the observer's own account.
    entries = _ledger_entries_for_event(event_id)
    own_entries = [entry for entry in entries if _norm(entry["account_id"]) == obs]
    legs, unpaired = _ledger_legs(entries)
    own_legs = [leg for leg in legs if _norm(leg["from"]) == obs or _norm(leg["to"]) == obs]
    right_legs = [leg for leg in legs if leg["asset_type"] == "RIGHT"]
    transfer_views = _right_transfer_views(event_id, right_legs)
    own_right_views = [
        view
        for view in transfer_views
        if _norm(view.get("before", {}).get("holder")) == obs
        or _norm(view.get("after", {}).get("holder")) == obs
    ]
    if not own_entries and not own_right_views:
        return _denial(explanation, observer, as_of=as_of_dt)

    event_hint = matching[0] if matching else None
    actor = _event_actor_id(event_hint) if event_hint is not None else None
    executed_at = (
        (event_hint.get("payload") or {}).get("executed_at")
        or (event_hint.get("payload") or {}).get("settled_at")
        or (event_hint.get("payload") or {}).get("defaulted_at")
        or event_hint.get("occurred_at")
        if event_hint is not None
        else None
    )
    own_cash_delta = sum(entry["delta"] for entry in own_entries if entry["asset_type"] == "CASH")
    own_changes = _aggregate_changes(own_entries)
    own_legs_view = [
        {
            "from": leg["from"],
            "to": leg["to"],
            "asset_type": leg["asset_type"],
            "symbol": leg["symbol"],
            "quantity": leg["quantity"],
            "unit": leg["unit"],
            "ledger_entry_ids": leg["ledger_entry_ids"],
        }
        for leg in own_legs
    ]
    own_actual_state = "paid" if own_legs or own_entries else "no_own_ledger_entry"
    own_cash_received = sum(
        float(leg["quantity"])
        for leg in own_legs
        if leg["asset_type"] == "CASH" and _norm(leg["to"]) == obs
    )
    own_cash_paid = sum(
        float(leg["quantity"])
        for leg in own_legs
        if leg["asset_type"] == "CASH" and _norm(leg["from"]) == obs
    )
    own_right_transferred = any(
        _norm(view.get("before", {}).get("holder")) == obs for view in own_right_views
    )
    unknowns = [
        {
            "code": "contract_control_evidence_unavailable",
            "message": "合约行缺失或观察者不是合约当事人：条款版本、公式应付、触发身份授权依据、控制权与待执行规则无法从本视角重建。",
        },
        {
            "code": "independent_debt_not_modeled",
            "message": "系统没有独立债务、原债余额或冲抵登记；不能从本次现金事实推断仍欠款。",
        },
    ]
    if event_hint is None:
        unknowns.append(
            {
                "code": "trigger_event_not_found",
                "message": "账本分录存在，但找不到可归属的规则/结算事件；触发时间与身份未知。",
            }
        )
    summary = (
        "仅能核对本次结算中与观察者账户相关的账本/权利事实（合约控制证据不可用或观察者不是合约当事人）："
        f"现金净变化 {_fmt(own_cash_delta)} 信用点；"
        + (f"收到 {_fmt(own_cash_received)}、付出 {_fmt(own_cash_paid)} 信用点的已配对腿；" if own_legs else "没有可归属的配对腿；")
        + (
            "权利转移 "
            + str(len(own_right_views))
            + " 次；"
            if own_right_views
            else ""
        )
        + "公式应付、条款版本、控制权与独立债务不能由本视角确定；不得据此声称仍有待付义务或已使用权利。"
    )
    evidence = []
    if event_hint is not None:
        evidence.append({"kind": "event", **_event_summary(event_hint)})
    for entry in own_entries:
        evidence.append(
            {
                "kind": "ledger_entry",
                "entry_id": entry["entry_id"],
                "account_id": entry["account_id"],
                "asset_type": entry["asset_type"],
                "symbol": entry["symbol"],
                "delta": entry["delta"],
                "event_id": entry["event_id"],
            }
        )
    for view in own_right_views:
        evidence.append(
            {
                "kind": "right_event",
                "event_id": view.get("right_event_id"),
                "event_type": view.get("event_type"),
                "credential_id": view.get("credential_id"),
                "version": view.get("version"),
                "occurred_at": view.get("occurred_at"),
            }
        )
    return {
        "schema": SCHEMA_VERSION,
        "explanation": explanation,
        "audience": "private",
        "observer": str(observer),
        "as_of": _iso(as_of_dt) if as_of_dt is not None else None,
        "status": "ok_limited",
        "scope": "observer_own_ledger_and_right_facts_only",
        "summary": summary,
        "target": {"settlement_event_id": event_id},
        "execution": (
            {
                "kind": "limited_receipt",
                "rule_id": (event_hint.get("payload") or {}).get("rule_id") if event_hint is not None and event_hint.get("logical_type") == _RULE_EVENT else None,
                "executed": (event_hint.get("payload") or {}).get("executed") if event_hint is not None and event_hint.get("logical_type") == _RULE_EVENT else None,
                "executed_at": executed_at,
                "actor": actor,
                "note": "只呈现事件时间/身份；触发授权依据不可重建。",
            }
            if event_hint is not None
            else None
        ),
        "identity": {
            "triggered_by": actor,
            "actor_source": "event.actor_json" if event_hint is not None else None,
            "authorization_basis": "unknown: contract evidence unavailable in this view",
        },
        "timing": {
            "executed_at": executed_at,
            "event_occurred_at": event_hint.get("occurred_at") if event_hint is not None else None,
            "settlement_event_id": event_id,
            "as_of": _iso(as_of_dt) if as_of_dt is not None else None,
        },
        "terms": {
            "status": "missing",
            "note": "合约控制证据不可用或观察者不是当事人；不读取/不展示条款。",
        },
        "condition": {
            "expression": None,
            "expression_status": "not_visible",
            "result": None,
            "result_basis": "contract control evidence unavailable",
            "read_refs": [],
            "readings": [],
            "read_constraints": [],
            "unresolved": [],
            "notes": ["本视角不还原条件；不补读当前状态。"],
        },
        "formula": {
            "status": "unknown",
            "source": "contract_control_evidence_unavailable",
            "cash_total": None,
            "by_asset": {},
            "by_group": [],
            "legs": [],
            "shortfall_vs_actual": None,
            "shortfall_event": None,
            "fill_ratio": None,
            "fill_ratio_source": None,
            "notes": ["公式应付需要条款版本与求值记录；本视角不可用。"],
        },
        "actual": {
            "state": own_actual_state,
            "scope": "observer_own_legs_only",
            "own_entry_count": len(own_entries),
            "own_leg_count": len(own_legs),
            "own_cash_delta": own_cash_delta,
            "own_cash_received": own_cash_received,
            "own_cash_paid": own_cash_paid,
            "own_legs": own_legs_view,
            "own_right_transfers": len(own_right_views),
            "cash_total": sum(float(leg["quantity"]) for leg in own_legs if leg["asset_type"] == "CASH"),
            "unpaired_entries": unpaired,
            "by_asset_type": {key: value for key, value in (("CASH", own_cash_delta),) if abs(value) > _EPS},
            "cash_arrived_by": {obs: own_cash_received} if own_cash_received > _EPS else {},
            "cash_paid_by": {obs: own_cash_paid} if own_cash_paid > _EPS else {},
            "notes": ["只为观察者自己的分录配对；其他当事人的腿不可见。"],
        },
        "settlement": {
            "contract_status_current": None,
            "status_source": "contract control evidence unavailable in this view",
            "settled": None,
            "defaulted": None,
            "fill_ratio": None,
            "fill_ratio_source": None,
            "note": "本视角不能把账本事实归属于 SETTLED 或 DEFAULTED 状态。",
        },
        "obligations": {
            "known": [],
            "pending_rules": [],
            "formula": None,
            "actual": None,
            "independent_debt": {
                "status": "unknown",
                "amount": None,
                "claim": "not_asserted",
                "reason": "没有独立债务/原债/冲抵证据；不能从本次现金事实推断仍欠款。",
            },
            "still_owed": {"status": "not_determined", "amount": None, "claim": "not_asserted"},
            "unknown": unknowns,
        },
        "rights": {
            "transfers": own_right_views,
            "referenced": [],
            "events": [
                {
                    "right_event_id": item.get("right_event_id"),
                    "event_type": item.get("event_type"),
                    "credential_id": item.get("credential_id"),
                    "version": item.get("version"),
                    "occurred_at": item.get("occurred_at"),
                }
                for item in own_right_views
            ],
            "usage": {
                "used_events": [],
                "attributed_to_this_execution": False,
                "note": "本视角不检查其他当事人的权利使用；未见不等于未使用。",
            },
        },
        "changes": own_changes,
        "graphs": _cycle_graphs(own_legs),
        "claims": {
            "can_claim_money_arrived": bool(own_cash_received > _EPS),
            "cash_arrived_for": [obs] if own_cash_received > _EPS else [],
            "cash_paid_by": [obs] if own_cash_paid > _EPS else [],
            "can_claim_rights_transferred": bool(own_right_transferred),
            "can_claim_right_used": False,
            "can_claim_contract_settled": None,
            "can_claim_formula_obligation_paid_in_full": False,
            "can_claim_still_owed": False,
            "basis": "observer's own ledger/right legs only; contract control evidence unavailable",
        },
        "unknowns": unknowns,
        "evidence": evidence,
        "coverage": {
            "complete": False,
            "full_historical_evidence": False,
            "degraded": True,
            "missing": ["contract_control_evidence"],
            "notes": [
                "已回退到观察者自己的现金/权利事实；未伪造条款、公式、触发授权或待执行义务。"
            ],
        },
    }


# ---------------------------------------------------------------------------
# Account period explanation + counterfactual comparison
# ---------------------------------------------------------------------------


def _event_economic_time_maps() -> Tuple[Dict[str, Tuple[str, datetime]], Dict[str, Tuple[str, datetime]]]:
    by_event: Dict[str, Tuple[str, datetime]] = {}
    by_settlement: Dict[str, Tuple[str, datetime]] = {}
    for event in _load_all_events():
        dt = event.get("occurred_dt")
        if dt is None:
            continue
        occurred = event.get("occurred_at")
        by_event[event["event_id"]] = (occurred, dt)
        payload = event.get("payload") or {}
        sid = payload.get("settlement_event_id")
        if sid:
            previous = by_settlement.get(str(sid))
            if previous is None or dt < previous[1]:
                by_settlement[str(sid)] = (occurred, dt)
    return by_event, by_settlement


def _entry_timing(
    entry: Dict[str, Any],
    by_event: Dict[str, Tuple[str, datetime]],
    by_settlement: Dict[str, Tuple[str, datetime]],
) -> Dict[str, Any]:
    event_id = str(entry.get("event_id") or "")
    if event_id in by_event:
        occurred, dt = by_event[event_id]
        return {"economic_at": occurred, "economic_dt": dt, "time_basis": "event.occurred_at (event_id match)"}
    if event_id in by_settlement:
        occurred, dt = by_settlement[event_id]
        return {
            "economic_at": occurred,
            "economic_dt": dt,
            "time_basis": "event.occurred_at (settlement_event_id link)",
        }
    recorded = _parse_dt(entry.get("recorded_at"))
    return {
        "economic_at": entry.get("recorded_at"),
        "economic_dt": recorded,
        "time_basis": "wall_clock_fallback: ledger.created_at; economic time not linked to a stored event",
    }


def _contracts_involving_account(account_id: str) -> List[Dict[str, Any]]:
    if not _table_exists("contracts"):
        return []
    target = _norm(account_id)
    try:
        rows = get_connection().execute(
            "SELECT contract_id, status, title, parties_json, required_signers_json, "
            "invited_parties_json, signed_parties_json, creator_id, trigger_policy_json, "
            "terms_json, rule_state_json, created_at, activated_at, updated_at, kind, has_rules "
            "FROM contracts ORDER BY rowid ASC"
        ).fetchall()
    except sqlite3.Error:
        return []
    out = []
    for row in rows:
        tokens: set = set()
        creator = _norm(row["creator_id"])
        if creator:
            tokens.add(creator)
        for field in ("parties_json", "required_signers_json", "invited_parties_json", "signed_parties_json"):
            try:
                values = json.loads(row[field] or "[]")
            except (TypeError, ValueError):
                continue
            if isinstance(values, list):
                for value in values:
                    norm = _norm(value)
                    if norm:
                        tokens.add(norm)
        if target in tokens:
            out.append(dict(row))
    return out


def _account_rights_view(
    account_id: str,
    *,
    from_dt: Optional[datetime],
    to_dt: Optional[datetime],
    as_of_dt: Optional[datetime],
) -> Dict[str, Any]:
    account = _norm(account_id)
    events: List[Dict[str, Any]] = []
    for event in _all_right_events():
        occurred_raw = event.get("occurred_at")
        occurred = _parse_dt(occurred_raw)
        if occurred is None:
            if from_dt or to_dt or as_of_dt:
                continue
            occurred = None
        else:
            if as_of_dt is not None and occurred > as_of_dt:
                continue
            if from_dt is not None and occurred < from_dt:
                continue
            if to_dt is not None and occurred > to_dt:
                continue
        involved = any(
            _norm(event.get(field)) == account
            for field in ("from_holder", "to_holder", "holder_id", "actor_id")
        )
        if not involved:
            continue
        etype = str(event.get("event_type") or "").upper()
        holder_before = event.get("from_holder") or event.get("holder_id")
        holder_after = event.get("to_holder") or event.get("holder_id")
        holding_delta = 0
        if etype == "ISSUED":
            if _norm(event.get("to_holder") or event.get("holder_id")) == account:
                holding_delta = 1
        elif etype == "TRANSFERRED":
            if _norm(event.get("from_holder")) == account:
                holding_delta -= 1
            if _norm(event.get("to_holder")) == account:
                holding_delta += 1
        events.append(
            {
                "right_event_id": event.get("event_id"),
                "event_type": etype,
                "credential_id": event.get("credential_id"),
                "version": event.get("version"),
                "occurred_at": event.get("occurred_at"),
                "actor_id": event.get("actor_id"),
                "from_holder": event.get("from_holder"),
                "to_holder": event.get("to_holder"),
                "holder_id": event.get("holder_id"),
                "before_holder": holder_before,
                "after_holder": holder_after,
                "holding_delta": holding_delta,
                "status_after": _right_status_after_event(etype),
            }
        )
    by_credential: Dict[str, Dict[str, Any]] = {}
    for event in events:
        cid = str(event["credential_id"])
        item = by_credential.setdefault(
            cid,
            {
                "credential_id": cid,
                "holding_delta": 0,
                "transfers_in": 0,
                "transfers_out": 0,
                "events": [],
            },
        )
        item["holding_delta"] += int(event["holding_delta"])
        if event["event_type"] == "TRANSFERRED":
            if _norm(event.get("from_holder")) == account:
                item["transfers_out"] += 1
            if _norm(event.get("to_holder")) == account:
                item["transfers_in"] += 1
        item["events"].append(event["right_event_id"])
    return {
        "events": events,
        "transfers": [event for event in events if event["event_type"] == "TRANSFERRED"],
        "by_credential": dict(sorted(by_credential.items())),
        "note": "只列出持有、转让、锁定、核销等事件中涉及本账户的凭证；其他账户的凭证不可见。",
    }


def _validate_evidence_dict(value: Any, *, name: str, amount_key: str) -> Tuple[float, str]:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    amount = _finite(value.get(amount_key))
    if amount is None or amount < 0:
        raise ValueError(f"{name}.{amount_key} must be a finite number >= 0")
    source = str(value.get("source") or "").strip()
    if not source:
        raise ValueError(f"{name}.source is required")
    return float(amount), source


def explain_account_period(
    account_id: str,
    *,
    observer: str,
    from_at: Any = None,
    to_at: Any = None,
    as_of: Any = None,
    liquidity_evidence: Optional[Dict[str, Any]] = None,
    next_payment_evidence: Optional[Dict[str, Any]] = None,
    include_account_report: bool = True,
) -> Dict[str, Any]:
    """Explain one account's period changes and reconcile cash to the ledger.

    * ``from_at`` / ``to_at`` / ``as_of`` filter ledger entries by economic
      time (event occurred_at where linked; wall-clock fallback is labelled).
    * Closing cash is taken from the current snapshot only for a current,
      open-ended period.  A historical cutoff never uses today's snapshot as
      the historical closing balance.
    * Occupancy/freeze evidence is not modelled in this system.  A liquidity
      gap is only computed when the caller supplies explicitly-labelled
      evidence; otherwise the gap stays ``unknown``.
    """

    explanation = "account_period"
    if as_of is not None and _parse_dt(as_of) is None:
        raise ValueError("invalid as_of")
    if from_at is not None and _parse_dt(from_at) is None:
        raise ValueError("invalid from_at")
    if to_at is not None and _parse_dt(to_at) is None:
        raise ValueError("invalid to_at")
    account = _norm(account_id)
    obs = _norm(observer)
    if not account or obs != account:
        return _denial(explanation, observer, as_of=as_of)
    try:
        snapshot = get_snapshot(account)
    except Exception:
        return _denial(explanation, observer, as_of=as_of)
    closing_cash = _finite(snapshot.cash)
    if closing_cash is None:
        return _denial(explanation, observer, as_of=as_of)
    as_of_dt = _parse_dt(as_of) if as_of is not None else None
    from_dt = _parse_dt(from_at) if from_at is not None else None
    to_dt = _parse_dt(to_at) if to_at is not None else None
    reference_now = as_of_dt or economic_now()
    by_event, by_settlement = _event_economic_time_maps()

    raw_entries = _ledger_entries_for_account(account)
    decorated: List[Dict[str, Any]] = []
    for entry in raw_entries:
        timing = _entry_timing(entry, by_event, by_settlement)
        decorated.append({**entry, **timing})

    def order_key(entry: Dict[str, Any]) -> Tuple[datetime, int]:
        dt = entry.get("economic_dt")
        if dt is None:
            dt = datetime.min.replace(tzinfo=timezone.utc)
        return (dt, int(entry.get("ledger_order") or 0))

    decorated.sort(key=order_key)

    # Closing snapshot is only valid for an open-ended current view.
    closing_from_snapshot = bool(
        as_of_dt is None and (to_dt is None or to_dt >= reference_now)
    )
    closing_known = closing_from_snapshot
    all_cash_delta = sum(entry["delta"] for entry in decorated if entry["asset_type"] == "CASH")
    opening_all_implied: Optional[float] = (
        float(closing_cash - all_cash_delta) if closing_known else None
    )
    running: Dict[str, float] = {}
    if closing_known:
        current = float(opening_all_implied)  # type: ignore[arg-type]
        for entry in decorated:
            current += float(entry["delta"])
            running[entry["entry_id"]] = current

    included: List[Dict[str, Any]] = []
    excluded_time_unknown = 0
    for entry in decorated:
        econ_dt = entry.get("economic_dt")
        if as_of_dt is not None:
            if econ_dt is None:
                excluded_time_unknown += 1
                continue
            if econ_dt > as_of_dt:
                continue
        if from_dt is not None:
            if econ_dt is None:
                excluded_time_unknown += 1
                continue
            if econ_dt < from_dt:
                continue
        if to_dt is not None:
            if econ_dt is None:
                excluded_time_unknown += 1
                continue
            if econ_dt > to_dt:
                continue
        included.append(entry)

    # Flows grouped by settlement/event id, maintaining ledger/commit order.
    flows_map: Dict[str, Dict[str, Any]] = {}
    for entry in included:
        key = str(entry.get("event_id") or "")
        flow = flows_map.get(key)
        if flow is None:
            flow = {
                "event_id": key,
                "economic_at": entry.get("economic_at"),
                "time_basis": entry.get("time_basis"),
                "delta_cash": 0.0,
                "delta_by_asset": {},
                "entry_ids": [],
                "entry_count": 0,
                "_last_order": entry.get("ledger_order"),
            }
            flows_map[key] = flow
        flow["delta_cash"] += float(entry["delta"]) if entry["asset_type"] == "CASH" else 0.0
        asset_key = entry["asset_type"] if entry["asset_type"] == "CASH" else f"{entry['asset_type']}:{entry['symbol']}"
        flow["delta_by_asset"][asset_key] = flow["delta_by_asset"].get(asset_key, 0.0) + float(entry["delta"])
        flow["entry_ids"].append(entry["entry_id"])
        flow["entry_count"] += 1
        flow["_last_order"] = entry.get("ledger_order")
    flows: List[Dict[str, Any]] = []
    for flow in flows_map.values():
        balance_after = None
        if closing_known and flow["entry_ids"]:
            last_id = flow["entry_ids"][-1]
            balance_after = running.get(last_id)
        flows.append(
            {
                "event_id": flow["event_id"],
                "economic_at": flow["economic_at"],
                "time_basis": flow["time_basis"],
                "delta_cash": flow["delta_cash"],
                "delta_by_asset": dict(sorted(flow["delta_by_asset"].items())),
                "entry_ids": flow["entry_ids"],
                "entry_count": flow["entry_count"],
                "balance_after_cash": balance_after,
            }
        )
    flows.sort(
        key=lambda flow: (
            min(
                (
                    order_key(entry)
                    for entry in included
                    if entry["entry_id"] in set(flow["entry_ids"])
                ),
                default=(datetime.min.replace(tzinfo=timezone.utc), 0),
            ),
        )
    )

    # Aggregate changes by asset.
    changes_map: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for entry in included:
        key = (entry["asset_type"], entry["symbol"])
        item = changes_map.setdefault(
            key,
            {
                "asset_type": entry["asset_type"],
                "symbol": entry["symbol"],
                "unit": _unit_for(entry["asset_type"]),
                "delta": 0.0,
                "inflow": 0.0,
                "outflow": 0.0,
                "entry_count": 0,
            },
        )
        delta = float(entry["delta"])
        item["delta"] += delta
        if delta > 0:
            item["inflow"] += delta
        elif delta < 0:
            item["outflow"] += -delta
        item["entry_count"] += 1
    changes = [
        {
            "asset_type": item["asset_type"],
            "symbol": item["symbol"],
            "delta": item["delta"],
            "inflow": item["inflow"],
            "outflow": item["outflow"],
            "entry_count": item["entry_count"],
            "unit": item["unit"],
        }
        for _, item in sorted(changes_map.items())
    ]
    cash_change = next(
        (item for item in changes if item["asset_type"] == "CASH" and item["symbol"] == "CASH"),
        None,
    )
    cash_delta_period = float(cash_change["delta"]) if cash_change is not None else 0.0

    # Period opening/closing for cash (ledger-implied; opening funds are not recorded).
    cash_entries_included = [entry for entry in included if entry["asset_type"] == "CASH"]
    opening_period_implied: Optional[float] = None
    if closing_known:
        if cash_entries_included:
            first = cash_entries_included[0]
            if first["entry_id"] in running:
                opening_period_implied = running[first["entry_id"]] - float(first["delta"])
        else:
            opening_period_implied = closing_cash
    cash_closing = closing_cash if closing_known else None
    cash_identity_holds: Optional[bool] = None
    if opening_period_implied is not None and cash_closing is not None:
        cash_identity_holds = abs(
            (opening_period_implied + cash_delta_period) - cash_closing
        ) <= max(1e-6, abs(cash_closing) * 1e-9)
    reconciliation = {
        "cash_delta_period": cash_delta_period,
        "cash_opening_implied": opening_period_implied,
        "cash_closing": cash_closing,
        "cash_identity_holds": cash_identity_holds,
        "closing_from_current_snapshot": closing_known,
        "opening_basis": (
            "implied: cash closing - all recorded ledger cash deltas; account initial funding and direct writes are not in ledger"
        ),
        "note": (
            "期初余额为按账本倒推的值，不是经审计期初；accounts 初始资金与直接改账通常不在 ledger_entries 中。"
            if closing_known
            else "历史截止点不使用当前快照作为期末余额；期末与期初现金未知。"
        ),
    }

    # Key turn: first sign reversal; otherwise largest single entry.
    key_pool = cash_entries_included if cash_entries_included else included
    key_entry: Optional[Dict[str, Any]] = None
    if key_pool:
        previous_sign = 0
        reversal = None
        for index, entry in enumerate(key_pool):
            delta = float(entry["delta"])
            sign = 1 if delta > _EPS else (-1 if delta < -_EPS else 0)
            if sign == 0:
                continue
            if previous_sign != 0 and sign != previous_sign:
                reversal = (index, entry)
                break
            previous_sign = sign
        chosen = reversal or max(
            enumerate(key_pool), key=lambda pair: abs(float(pair[1]["delta"]))
        )
        idx, entry = chosen
        reason = "sign_reversal" if reversal is not None else "largest_single_entry"
        key_asset = entry["asset_type"]
        key_symbol = entry["symbol"]
        same_asset = [
            item
            for item in included
            if item["asset_type"] == key_asset and item["symbol"] == key_symbol
        ]
        total_same_asset = sum(float(item["delta"]) for item in same_asset)
        rest_total = total_same_asset - float(entry["delta"])
        rest_count = len(same_asset) - 1
        key_entry = {
            "entry_id": entry["entry_id"],
            "event_id": entry["event_id"],
            "asset_type": key_asset,
            "symbol": key_symbol,
            "delta": float(entry["delta"]),
            "unit": _unit_for(key_asset),
            "index_in_period_entries": idx,
            "economic_at": entry.get("economic_at"),
            "time_basis": entry.get("time_basis"),
            "reason": reason,
            "balance_after_cash": running.get(entry["entry_id"]) if key_asset == "CASH" else None,
            "same_asset_total_delta": total_same_asset,
            "rest_entry_count": rest_count,
            "rest_total": rest_total,
            "reconciles": abs((float(entry["delta"]) + rest_total) - total_same_asset) <= 1e-6,
        }

    # Rights.
    rights_block = _account_rights_view(
        account, from_dt=from_dt, to_dt=to_dt, as_of_dt=as_of_dt
    )
    rights_used_events = [
        event
        for event in rights_block["events"]
        if event["event_type"] == "USED"
    ]

    # Contract/obligation link.
    contract_rows = _contracts_involving_account(account)
    pending_rules: List[Dict[str, Any]] = []
    for contract_row in contract_rows:
        if str(contract_row.get("status") or "").upper() != "ACTIVE":
            continue
        cid = str(contract_row.get("contract_id") or "")
        try:
            contract_explanation = explain_contract(cid, observer=account, as_of=as_of)
        except Exception:
            continue
        if contract_explanation.get("status") != "ok":
            continue
        for item in contract_explanation.get("pending_rules") or []:
            pending_rules.append({"contract_id": cid, **item})
    account_report_ref: Dict[str, Any]
    if include_account_report:
        try:
            from ifrontier.services.account_report import build_account_report

            report = build_account_report(account, now=reference_now)
            account_report_ref = {
                "available": True,
                "cash_balance": report.get("cash", {}).get("balance"),
                "asset_side_total_reference_value": report.get("asset_side", {}).get("total_reference_value"),
                "asset_side_complete": report.get("asset_side", {}).get("complete"),
                "obligations_status": report.get("obligations", {}).get("status"),
                "guarantees_status": report.get("guarantees", {}).get("status"),
                "net_worth_status": report.get("net_worth", {}).get("status"),
                "contract_involving_account": (report.get("obligations", {}).get("contract_inventory") or {}).get("involving_account"),
                "active_contract_involving_account": (report.get("obligations", {}).get("contract_inventory") or {}).get("active_involving_account"),
                "warning_codes": sorted({str(w.get("code")) for w in report.get("warnings") or []}),
                "note": "复用现有账户报告的口径/不可知项；该报告是读取时快照，不是历史快照。",
            }
        except Exception as exc:
            account_report_ref = {"available": False, "reason": type(exc).__name__}
    else:
        account_report_ref = {"available": False, "reason": "not_requested"}

    # Liquidity / occupancy evidence.  There is no system occupancy model, so
    # a gap is only computed for explicitly supplied, labelled evidence.
    model_available = False
    try:
        from ifrontier.services.account_report import RESERVATION_MODEL_AVAILABLE

        model_available = bool(RESERVATION_MODEL_AVAILABLE)
    except Exception:
        model_available = False
    available_cash: Optional[float] = None
    unavailable_cash: Optional[float] = None
    liquidity_status = "unknown"
    liquidity_basis: Optional[str] = None
    liquidity_source: Optional[str] = None
    next_payment: Optional[float] = None
    next_payment_source: Optional[str] = None
    gap: Optional[float] = None
    gap_reported = False
    liquidity_notes: List[str] = []
    if liquidity_evidence is not None:
        unavailable_cash, liquidity_source = _validate_evidence_dict(
            liquidity_evidence, name="liquidity_evidence", amount_key="unavailable_cash"
        )
        liquidity_basis = "caller_supplied_evidence_not_system_recorded"
        if closing_known:
            available_cash = float(closing_cash - unavailable_cash)
            liquidity_status = "conditional_on_supplied_evidence"
            liquidity_notes.append(
                "占用金额来自调用者明确提供的证据，本模块未从账户/合约/权利记录中验证；"
                "当前系统没有冻结/预留表。"
            )
        else:
            liquidity_status = "unknown_closing_balance"
            liquidity_notes.append("历史截止点缺少期末现金；不能用当前余额计算可用资金。")
    if next_payment_evidence is not None:
        next_payment, next_payment_source = _validate_evidence_dict(
            next_payment_evidence, name="next_payment_evidence", amount_key="amount"
        )
    if available_cash is not None and next_payment is not None:
        gap = max(0.0, next_payment - available_cash)
        gap_reported = True
    elif liquidity_evidence is None:
        liquidity_status = "unknown"
        liquidity_notes.append(
            "没有冻结/预留/占用证据；系统也没有占用模型（account_report.RESERVATION_MODEL_AVAILABLE="
            f"{model_available}）。不根据余额推断可用资金或缺口。"
        )
    liquidity = {
        "status": liquidity_status,
        "model_available": model_available,
        "cash_balance": closing_cash if closing_known else None,
        "unavailable_cash": unavailable_cash,
        "available_cash": available_cash,
        "next_payment": next_payment,
        "gap_vs_next_payment": gap,
        "gap_reported": gap_reported,
        "evidence_basis": liquidity_basis,
        "evidence_source": liquidity_source,
        "next_payment_source": next_payment_source,
        "system_recorded": False,
        "notes": liquidity_notes,
    }

    # Known & unknown obligations.
    unknowns: List[Dict[str, Any]] = []

    def add_unknown(code: str, message: str) -> None:
        if not any(item.get("code") == code for item in unknowns):
            unknowns.append({"code": code, "message": message})

    add_unknown(
        "reservation_model_absent",
        "系统没有冻结/预留/占用模型；可用资金与确定性付款缺口只能保持 unknown（除非显式标注的假设证据）。",
    )
    add_unknown(
        "opening_balance_not_recorded",
        "账户初始资金/直接改账不在 ledger；期初余额为倒推值，不是经审计期初。",
    )
    add_unknown(
        "independent_debt_not_modeled",
        "系统没有独立债务、原债余额、担保或抵销模型；不能从余额或流水推断仍欠款。",
    )
    if excluded_time_unknown:
        add_unknown(
            "ledger_time_unknown_excluded",
            f"有 {excluded_time_unknown} 笔分录缺少可归属的经济时间，在历史范围过滤中被排除；覆盖不完整。",
        )
    if rights_block["events"] and not rights_used_events:
        add_unknown(
            "right_use_not_evidenced",
            "看到权利签发/转让事件，但没有 USED/核销事件；持有或转让不等于已使用。",
        )
    if not contract_rows:
        add_unknown(
            "account_not_linked_to_contracts",
            "该账户不是任何合约的当事人/签署人/创建者；合约义务未与该账户关联，独立债务与保证未知。",
        )
    obligations = {
        "known": [
            {
                "kind": "executed_ledger_changes",
                "note": "已提交分录见 changes/flows；它们证明发生过的资产变动，不自动构成利润、债务清偿或未来义务。",
            },
            *pending_rules,
        ],
        "pending_rules": pending_rules,
        "independent_debt": {
            "status": "unknown",
            "amount": None,
            "claim": "not_asserted",
            "reason": "系统没有独立债务、原债余额、担保或抵销模型。",
        },
        "guarantees": {
            "status": "unknown",
            "amount": None,
            "reason": "系统没有担保/抵押/或有承诺模型；不从条款标题或备注推断。",
        },
        "reservations": {
            "status": "unknown",
            "amount": None,
            "reason": "系统没有冻结/预留/占用模型。",
        },
        "account_report_reference": account_report_ref,
        "unknown": unknowns,
    }

    # Summary.
    parts: List[str] = [f"账户 {account} 期间："]
    if included:
        asset_texts = []
        for item in changes:
            label = "CASH" if item["asset_type"] == "CASH" else f"{item['asset_type']}:{item['symbol']}"
            asset_texts.append(f"{label} 净变化 {_fmt(item['delta'])} {item['unit']}")
        parts.append(
            f"{len(flows)} 个业务事件、{len(included)} 笔分录；"
            + "；".join(asset_texts)
            + "。"
        )
        if cash_change is not None:
            parts.append(
                f"其中现金流入 {_fmt(cash_change['inflow'])}、流出 {_fmt(cash_change['outflow'])}、"
                f"净变化 {_fmt(cash_change['delta'])} 信用点。"
            )
        if key_entry is not None:
            parts.append(
                f"关键转折为第 {key_entry['index_in_period_entries'] + 1} 笔分录"
                f"（{_fmt(key_entry['delta'])} {key_entry['unit']}，"
                f"{'方向反转' if key_entry['reason'] == 'sign_reversal' else '最大单笔'}，"
                f"事件 {key_entry['event_id']}）；其余 {key_entry['rest_entry_count']} 笔同资产合计 "
                f"{_fmt(key_entry['rest_total'])}，与同资产合计 {_fmt(key_entry['same_asset_total_delta'])} 对平。"
            )
        if cash_identity_holds is not None:
            parts.append(
                f"现金对账：隐含期初 {_fmt(opening_period_implied)} + 期间现金变化 {_fmt(cash_delta_period)} "
                f"= 期末 {_fmt(cash_closing)}（{'成立' if cash_identity_holds else '不成立'}）；"
                "期初为倒推值。"
            )
    else:
        parts.append("没有符合范围的账本分录；不能据此声称没有其他资金变动（初始资金/直接改账不在账本）。")
    if rights_block["events"]:
        rights_parts = []
        for cid, item in rights_block["by_credential"].items():
            rights_parts.append(
                f"{cid} 持有净变化 {item['holding_delta']}（转入 {item['transfers_in']}、转出 {item['transfers_out']}）"
            )
        parts.append("权利变化：" + "；".join(rights_parts) + "；权利不按现金累加。" + ("未见 USED 事件。" if not rights_used_events else "存在 USED 事件。"))
    if liquidity["status"] == "unknown":
        parts.append("占用/冻结证据缺失：不判断可用资金或下一笔付款缺口。")
    elif liquidity["gap_reported"]:
        parts.append(
            f"在明确假设下：现金 {_fmt(liquidity['cash_balance'])} − 占用 {_fmt(liquidity['unavailable_cash'])} "
            f"= 可用 {_fmt(liquidity['available_cash'])}；下一笔付款 {_fmt(liquidity['next_payment'])}；"
            f"缺口 {_fmt(liquidity['gap_vs_next_payment'])}（假设证据，不是系统占用记录）。"
        )
    elif liquidity["status"] == "conditional_on_supplied_evidence":
        parts.append("在明确假设下给出占用后可用资金；没有下一笔确定付款证据，不报缺口。")
    if pending_rules:
        parts.append(f"已知附条件待执行规则 {len(pending_rules)} 条（尚未成立应付）。")
    summary = "".join(parts)

    evidence: List[Dict[str, Any]] = [
        {
            "kind": "account_snapshot",
            "account_id": account,
            "cash": closing_cash,
            "observed": "current read-time snapshot",
        }
    ]
    for entry in included:
        evidence.append(
            {
                "kind": "ledger_entry",
                "entry_id": entry["entry_id"],
                "account_id": entry["account_id"],
                "asset_type": entry["asset_type"],
                "symbol": entry["symbol"],
                "delta": entry["delta"],
                "event_id": entry["event_id"],
                "economic_at": entry.get("economic_at"),
                "time_basis": entry.get("time_basis"),
            }
        )
    for event in rights_block["events"]:
        evidence.append(
            {
                "kind": "right_event",
                "event_id": event.get("right_event_id"),
                "event_type": event.get("event_type"),
                "credential_id": event.get("credential_id"),
                "occurred_at": event.get("occurred_at"),
            }
        )
    if liquidity_evidence is not None:
        evidence.append(
            {
                "kind": "caller_supplied_liquidity_evidence",
                "source": liquidity_source,
                "unavailable_cash": unavailable_cash,
                "system_recorded": False,
            }
        )
    if next_payment_evidence is not None:
        evidence.append(
            {
                "kind": "caller_supplied_next_payment_evidence",
                "source": next_payment_source,
                "amount": next_payment,
                "system_recorded": False,
            }
        )

    closing_missing = not closing_known
    ledger_complete = bool((not excluded_time_unknown) and ((not closing_known) or cash_identity_holds is not False))
    missing: List[str] = []
    if closing_missing:
        missing.append("closing_balance_at_cutoff_unknown")
    if excluded_time_unknown:
        missing.append("ledger_time_unknown")
    if liquidity_evidence is None:
        missing.append("occupancy_evidence")
    coverage = {
        "complete": bool(ledger_complete and liquidity_evidence is not None and next_payment_evidence is not None),
        "ledger_reconciliation_complete": ledger_complete,
        "available_funds_complete": bool(liquidity_evidence is not None and next_payment_evidence is not None),
        "full_historical_evidence": bool(
            as_of_dt is None
            and closing_known
            and not excluded_time_unknown
            and all(entry.get("economic_dt") is not None for entry in included)
        ),
        "degraded": bool(closing_missing or excluded_time_unknown),
        "missing": missing,
        "notes": [
            "占用/冻结模型不存在；缺口只有在调用者提供明确标注的证据时才会计算。",
            "账户初始资金与直接改账不在 ledger；期初为倒推值。",
            "账本 created_at 是墙钟；经济时间优先由 events.occurred_at（event_id 或 settlement_event_id）映射。",
        ],
    }

    return {
        "schema": SCHEMA_VERSION,
        "explanation": "account_period",
        "audience": "private",
        "observer": str(observer),
        "as_of": _iso(as_of_dt) if as_of_dt is not None else None,
        "status": "ok",
        "summary": summary,
        "target": {
            "account_id": account,
            "from_at": _iso(from_dt) if from_dt is not None else None,
            "to_at": _iso(to_dt) if to_dt is not None else None,
            "as_of": _iso(as_of_dt) if as_of_dt is not None else None,
        },
        "changes": changes,
        "flows": flows,
        "entries": [
            {
                "entry_id": entry["entry_id"],
                "event_id": entry["event_id"],
                "account_id": entry["account_id"],
                "asset_type": entry["asset_type"],
                "symbol": entry["symbol"],
                "delta": entry["delta"],
                "unit": _unit_for(entry["asset_type"]),
                "economic_at": entry.get("economic_at"),
                "time_basis": entry.get("time_basis"),
                "ledger_order": entry.get("ledger_order"),
                "recorded_at": entry.get("recorded_at"),
                "balance_after_cash": running.get(entry["entry_id"]) if entry["asset_type"] == "CASH" else None,
            }
            for entry in included
        ],
        "key_entry": key_entry,
        "reconciliation": reconciliation,
        "rights": rights_block,
        "obligations": obligations,
        "liquidity": liquidity,
        "account_report_reference": account_report_ref,
        "claims": {
            "can_claim_cash_delta": cash_change is not None,
            "can_claim_available_cash": liquid_claim_available(liquidity, closing_known),
            "can_claim_liquidity_gap": bool(gap_reported and liquidity_basis is not None),
            "can_claim_right_used": bool(rights_used_events),
            "can_claim_still_owed": False,
            "basis": "ledger entries + current snapshot; occupancy only when explicitly supplied",
        },
        "unknowns": unknowns,
        "evidence": evidence,
        "coverage": coverage,
    }


def liquid_claim_available(liquidity: Dict[str, Any], closing_known: bool) -> bool:
    return bool(closing_known and liquidity.get("status") == "conditional_on_supplied_evidence")


def compare_account_paths(
    account_id: str,
    *,
    observer: str,
    baselines: Sequence[Dict[str, Any]],
    from_at: Any = None,
    to_at: Any = None,
    as_of: Any = None,
    liquidity_evidence: Optional[Dict[str, Any]] = None,
    next_payment_evidence: Optional[Dict[str, Any]] = None,
    include_account_report: bool = True,
) -> Dict[str, Any]:
    """Actual period + caller-defined counterfactual baselines (no writes).

    Each baseline computes ``ending = opening_cash + sum(flows[].delta)`` and
    ``difference = ending - actual ending cash``.  Both actual and comparison
    are kept in separate sections; the actual section is the same ledger-based
    result as :func:`explain_account_period`.
    """

    actual = explain_account_period(
        account_id,
        observer=observer,
        from_at=from_at,
        to_at=to_at,
        as_of=as_of,
        liquidity_evidence=liquidity_evidence,
        next_payment_evidence=next_payment_evidence,
        include_account_report=include_account_report,
    )
    if actual.get("status") != "ok":
        return actual
    if not isinstance(baselines, (list, tuple)):
        raise ValueError("baselines must be a list")
    actual_ending = actual["reconciliation"].get("cash_closing")
    actual_delta = actual["reconciliation"].get("cash_delta_period")
    comparisons: List[Dict[str, Any]] = []
    for index, baseline in enumerate(baselines):
        if not isinstance(baseline, dict):
            raise ValueError("each baseline must be an object")
        label = str(baseline.get("label") or f"baseline {index + 1}")
        opening = _finite(baseline.get("opening_cash"))
        if opening is None:
            raise ValueError("baseline.opening_cash must be finite")
        raw_flows = baseline.get("flows") or []
        if not isinstance(raw_flows, list):
            raise ValueError("baseline.flows must be a list")
        flows_out = []
        for flow in raw_flows:
            if not isinstance(flow, dict):
                raise ValueError("baseline flow must be an object")
            delta = _finite(flow.get("delta"))
            if delta is None:
                raise ValueError("baseline flow delta must be finite")
            flow_label = str(flow.get("label") or "flow")
            flows_out.append({"label": flow_label, "delta": float(delta), "unit": "credit"})
        ending = float(opening) + sum(item["delta"] for item in flows_out)
        baseline_minus_actual = (
            ending - float(actual_ending) if actual_ending is not None else None
        )
        actual_advantage = (
            float(actual_ending) - ending if actual_ending is not None else None
        )
        assumptions = baseline.get("assumptions") or []
        if isinstance(assumptions, str):
            assumptions = [assumptions]
        if not isinstance(assumptions, list):
            assumptions = [str(assumptions)]
        comparisons.append(
            {
                "index": index,
                "label": label,
                "starting_point": baseline.get("starting_point"),
                "basis": baseline.get("basis") or "caller_supplied_assumption",
                "opening_cash": float(opening),
                "flows": flows_out,
                "ending_cash": ending,
                "assumptions": [str(item) for item in assumptions],
                "difference_vs_actual_ending": baseline_minus_actual,
                "actual_advantage_vs_baseline": actual_advantage,
                "difference_unit": "credit",
                "is_hypothetical": True,
                "writes_ledger": False,
        "formula": (
            "ending = opening_cash + sum(flows.delta); "
            "actual_advantage_vs_baseline = actual_ending - ending"
        ),
            }
        )
    comparison = {
        "kind": "counterfactual",
        "actual": {
            "account_id": _norm(account_id),
            "cash_delta_period": actual_delta,
            "cash_ending": actual_ending,
            "unit": "credit",
            "source": "actual ledger entries + current snapshot",
        },
        "baselines": comparisons,
        "writes_ledger": False,
        "note": "对照为调用者给定的有边界假设，不是系统事实；实际区与对照区严格分开；比较不写账、不推进时钟。",
    }
    out = dict(actual)
    out["explanation"] = "account_comparison"
    out["comparison"] = comparison
    compare_text: List[str] = []
    for item in comparisons:
        if item["actual_advantage_vs_baseline"] is None:
            compare_text.append(f"{item['label']}: 期末 {_fmt(item['ending_cash'])}（实际期末未知）")
        else:
            advantage = float(item["actual_advantage_vs_baseline"])
            actual_ending_text = _fmt(actual_ending)
            if abs(advantage) <= 1e-9:
                relation = f"实际期末 {actual_ending_text} 与假设对照相同"
            elif advantage > 0:
                relation = f"实际期末 {actual_ending_text} 较假设对照多 {_fmt(advantage)} 信用点"
            else:
                relation = f"实际期末 {actual_ending_text} 较假设对照少 {_fmt(-advantage)} 信用点"
            compare_text.append(
                f"{item['label']}: 假设期末 {_fmt(item['ending_cash'])}，{relation}"
            )
    out["summary"] = actual["summary"] + " 对照（假设、不写账）：" + "；".join(compare_text) + "。"
    return out


# ---------------------------------------------------------------------------
# Public history and role review (bluegold read-only views)
# ---------------------------------------------------------------------------


def explain_public_history(*, as_of: Any = None) -> Dict[str, Any]:
    """Strictly public, deterministic history summary for performance/model input.

    Only chronicle entries with an explicit boolean ``public is True`` are
    exposed.  It deliberately does not inherit
    ``BlueGoldScenarioService.get_public_chronicle``'s legacy default-open
    behaviour for entries with a missing ``public`` flag (see the audit note in
    the delivery report).  Internal news ids, host inputs, private reviews and
    balances are never read into the output.
    """

    if as_of is not None and _parse_dt(as_of) is None:
        raise ValueError("invalid as_of")
    as_of_dt = _parse_dt(as_of) if as_of is not None else None
    state = None
    try:
        from ifrontier.services.bluegold import BlueGoldScenarioService

        state = BlueGoldScenarioService().get_state()
    except Exception:
        state = None
    raw_entries = state.get("chronicle") if isinstance(state, dict) else None
    public_entries: List[Dict[str, Any]] = []
    if isinstance(raw_entries, list):
        for index, entry in enumerate(raw_entries):
            if not isinstance(entry, dict):
                continue
            if entry.get("public") is not True:
                continue
            at_raw = entry.get("at")
            at_dt = _parse_dt(at_raw)
            if as_of_dt is not None and (at_dt is None or at_dt > as_of_dt):
                continue
            public_entries.append(
                {
                    "seq": int(entry.get("seq")) if isinstance(entry.get("seq"), int) else index + 1,
                    "at": at_raw,
                    "kind": str(entry.get("kind") or ""),
                    "text": str(entry.get("text") or ""),
                }
            )
    kinds: Dict[str, int] = defaultdict(int)
    for entry in public_entries:
        kinds[entry["kind"]] += 1
    model_input = {
        "public_only": True,
        "entries": [
            {"at": entry["at"], "kind": entry["kind"], "text": entry["text"]}
            for entry in public_entries
        ],
        "note": "下游演出/模型只应收到这些公开材料；本模块不调用模型、不读取私人字段。",
    }
    summary = (
        f"公开历史共 {len(public_entries)} 条，按原始顺序："
        + ("；".join(f"{entry['at']} [{entry['kind']}] {entry['text']}" for entry in public_entries) if public_entries else "无")
        + "。"
    )
    return {
        "schema": SCHEMA_VERSION,
        "explanation": "public_history",
        "audience": "public",
        "observer": "public",
        "as_of": _iso(as_of_dt) if as_of_dt is not None else None,
        "status": "ok",
        "summary": summary,
        "entries": public_entries,
        "entry_count": len(public_entries),
        "sequence": [entry["kind"] for entry in public_entries],
        "kind_counts": dict(sorted(kinds.items())),
        "performance_hints": [
            {"at": entry["at"], "kind": entry["kind"], "text": entry["text"]}
            for entry in public_entries
        ],
        "model_input": model_input,
        "claims": {
            "only_explicit_public_entries": True,
            "contains_internal_ids": False,
            "contains_private_reviews_or_balances": False,
        },
        "evidence": [
            {"kind": "public_chronicle_entry", "seq": entry["seq"], "at": entry["at"], "kind": entry["kind"]}
            for entry in public_entries
        ],
        "coverage": {
            "complete": True,
            "explicit_public_only": True,
            "notes": [
                "只读取 chronicle 中 public 严格为 True 且 at<=as_of 的条目。",
                "缺 public 标记的旧条目默认不公开；与 bluegold.get_public_chronicle 的缺省放行行为不同，旧条目需单独审计后再显式标记。",
                "未读取 host inputs、私人复盘、账户余额、新闻内部 id。",
            ],
        },
    }


def explain_role_review(
    role: str,
    *,
    observer: str,
    as_of: Any = None,
    audience: str = "private",
) -> Dict[str, Any]:
    """Read one bluegold role's own review/history (private, role-scoped).

    Historical cutoffs before the review was generated return an empty
    "not yet available" envelope rather than leaking future review text.
    """

    explanation = "role_review"
    if audience != "private":
        return _public_redaction(explanation, as_of=as_of)
    if as_of is not None and _parse_dt(as_of) is None:
        raise ValueError("invalid as_of")
    as_of_dt = _parse_dt(as_of) if as_of is not None else None
    try:
        from ifrontier.services.bluegold import ACTORS, ROLES, ROLE_LABELS
    except Exception:
        return _denial(explanation, observer, as_of=as_of_dt)
    role_norm = str(role or "").strip().lower()
    if role_norm not in ROLES:
        return _denial(explanation, observer, as_of=as_of_dt)
    actor = ACTORS[role_norm]
    if _norm(observer) != _norm(actor):
        return _denial(explanation, observer, as_of=as_of_dt)
    state = None
    try:
        from ifrontier.services.bluegold import BlueGoldScenarioService

        state = BlueGoldScenarioService().get_state()
    except Exception:
        state = None
    if not isinstance(state, dict):
        return {
            "schema": SCHEMA_VERSION,
            "explanation": explanation,
            "audience": "private",
            "observer": str(observer),
            "role": role_norm,
            "as_of": _iso(as_of_dt) if as_of_dt is not None else None,
            "status": "no_scenario",
            "summary": "当前没有可复盘的蓝金场景；不能提供个人复盘或已知/未知义务。",
            "changes": [],
            "rights": _empty_rights(),
            "obligations": {
                "known": [],
                "unknown": [{"code": "no_scenario", "message": "没有场景记录。"}],
                "independent_debt": {"status": "unknown", "amount": None, "claim": "not_asserted"},
            },
            "unknowns": [{"code": "no_scenario", "message": "没有场景记录。"}],
            "evidence": [],
            "coverage": {
                "complete": True,
                "full_historical_evidence": False,
                "degraded": False,
                "missing": [],
                "notes": ["没有场景时返回空复盘；不推断任何经济事实。"],
            },
            "assertions": {"can_claim_money_arrived": False, "can_claim_still_owed": False},
        }
    outcome_raw = state.get("outcome") if isinstance(state.get("outcome"), dict) else {}
    finalized_at = _parse_dt(outcome_raw.get("finalized_at")) if outcome_raw.get("finalized_at") else None
    if as_of_dt is not None and (finalized_at is None or as_of_dt < finalized_at):
        return {
            "schema": SCHEMA_VERSION,
            "explanation": explanation,
            "audience": "private",
            "observer": str(observer),
            "role": role_norm,
            "role_label": ROLE_LABELS.get(role_norm),
            "as_of": _iso(as_of_dt),
            "status": "not_yet_available_at_cutoff",
            "summary": "知识截止点之前个人复盘尚未生成；不展示未来才产生的复盘、结果或私人事实。",
            "changes": [],
            "rights": _empty_rights(),
            "obligations": {
                "known": [],
                "unknown": [{"code": "review_not_yet_generated", "message": "截止点前尚无个人复盘。"}],
                "independent_debt": {"status": "unknown", "amount": None, "claim": "not_asserted"},
            },
            "unknowns": [{"code": "review_not_yet_generated", "message": "截止点前尚无个人复盘。"}],
            "evidence": [],
            "coverage": {
                "complete": False,
                "full_historical_evidence": False,
                "degraded": False,
                "missing": ["review_not_yet_generated"],
                "notes": ["历史回看不泄露未来复盘。"],
            },
            "assertions": {"can_claim_money_arrived": False, "can_claim_still_owed": False},
        }
    history = (state.get("personal_history") or {}).get(role_norm)
    if not isinstance(history, dict):
        return {
            "schema": SCHEMA_VERSION,
            "explanation": explanation,
            "audience": "private",
            "observer": str(observer),
            "role": role_norm,
            "role_label": ROLE_LABELS.get(role_norm),
            "as_of": _iso(as_of_dt) if as_of_dt is not None else None,
            "status": "not_finalized",
            "summary": "场景尚未结算；个人复盘与结果尚未生成。",
            "changes": [],
            "rights": _empty_rights(),
            "obligations": {
                "known": [],
                "unknown": [{"code": "review_not_finalized", "message": "复盘尚未生成。"}],
                "independent_debt": {"status": "unknown", "amount": None, "claim": "not_asserted"},
            },
            "unknowns": [{"code": "review_not_finalized", "message": "复盘尚未生成。"}],
            "evidence": [],
            "coverage": {
                "complete": False,
                "full_historical_evidence": False,
                "degraded": False,
                "missing": ["review_not_finalized"],
                "notes": ["不提前展示未生成的复盘。"],
            },
            "assertions": {"can_claim_money_arrived": False, "can_claim_still_owed": False},
        }
    review_text = str(history.get("review_text") or "")
    role_outcome = history.get("outcome") if isinstance(history.get("outcome"), dict) else {}
    cash_delta = _finite(role_outcome.get("cash_delta"))
    final_cash = _finite(role_outcome.get("final_project_cash"))
    changes = []
    if cash_delta is not None:
        changes.append(
            {
                "scope": f"{role_norm} project account (role outcome)",
                "asset_type": "CASH",
                "symbol": "CASH",
                "delta": cash_delta,
                "unit": "credit",
                "source": "bluegold.personal_history.<role>.outcome.cash_delta",
            }
        )
    knowns: List[Dict[str, Any]] = []
    if isinstance(history.get("knows"), list):
        for item in history["knows"]:
            if isinstance(item, dict):
                knowns.append({"fact": item.get("fact"), "source": item.get("source")})
    unknowns = [
        {
            "code": "other_roles_private_facts_not_visible",
            "message": "其他角色的私人简报、合同、收款与复盘不在本视角；公开历史请另查公开视图。",
        },
        {
            "code": "independent_debt_not_modeled",
            "message": "个人复盘不能证明独立债务/原债/抵销；系统没有相应登记。",
        },
        {
            "code": "subjective_intent_not_recorded",
            "message": "记录文本中的动机/判断是既有叙述，不能当作已证事实。",
        },
    ]
    return {
        "schema": SCHEMA_VERSION,
        "explanation": explanation,
        "audience": "private",
        "observer": str(observer),
        "role": role_norm,
        "role_label": ROLE_LABELS.get(role_norm),
        "as_of": _iso(as_of_dt) if as_of_dt is not None else None,
        "status": "ok",
        "summary": review_text or "（复盘文本为空）",
        "recorded_review": {
            "text": review_text,
            "source": "bluegold.personal_history.<role>.review_text",
            "note": "既有复盘文本按记录呈现；它是记录/署名说法，不保证逐字准确；结构化字段与账本冲突时以账本/结构化证据为准。",
        },
        "outcome": dict(role_outcome),
        "changes": changes,
        "rights": _empty_rights(),
        "knows": knowns,
        "signed": history.get("signed") or [],
        "refused": history.get("refused") or [],
        "contracts": history.get("contracts") or [],
        "obligations": {
            "known": [
                {
                    "kind": "role_recorded_outcome",
                    "project_succeeded": role_outcome.get("project_succeeded"),
                    "cash_delta": cash_delta,
                    "unit": "credit",
                }
            ],
            "unknown": unknowns,
            "independent_debt": {
                "status": "unknown",
                "amount": None,
                "claim": "not_asserted",
                "reason": "个人复盘不构成独立债务/原债登记。",
            },
        },
        "claims": {
            "can_claim_money_arrived": False,
            "can_claim_still_owed": False,
            "basis": "personal review only; actual payment claims require the receipt explanation / ledger",
        },
        "unknowns": unknowns,
        "evidence": [
            {
                "kind": "personal_history",
                "role": role_norm,
                "source": "bluegold.personal_history.<role>",
                "fields": ["knows", "signed", "refused", "outcome", "review_text"],
            }
        ],
        "coverage": {
            "complete": True,
            "full_historical_evidence": False,
            "degraded": False,
            "missing": [],
            "notes": [
                "只呈现该角色自己的复盘与结果；不读取/返回其他角色私人字段。",
                "复盘文本是既有生成文本；若与账本/结构化结果不一致，以账本/结构化证据为准。",
            ],
        },
    }


__all__ = [
    "SCHEMA_VERSION",
    "compare_account_paths",
    "explain_account_period",
    "explain_contract",
    "explain_contract_execution",
    "explain_public_history",
    "explain_role_review",
    "explain_settlement_event",
]
