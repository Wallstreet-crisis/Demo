"""Observer-scoped evidence access and minimal disclosure (设计 15 §三).

A contract party may read the contract's terms, whether it executed, the overall
condition result and the committed actual payment.  That does *not* grant a
right to read another account's raw variable values, available balance /
position / right availability, shortfall amounts or the recorded default
reason.  Those facts are only disclosed to the account's owner/controller (see
``services.account_authority``).

This module contains the single redaction policy used by both the explanation
services and ``GET /contracts/{contract_id}/rule_events``.  Redaction is
deterministic and keeps entry counts/structure stable so the redacted output
does not become a side channel for the withheld values:

* recorded reads keep their entries; values become ``None`` with
  ``value_status == "insufficient_permission"``;
* comparisons that touch a withheld reference keep their operands/operators but
  lose the evaluated values and the branch result;
* availability entries keep the payer identity but lose ``available``,
  ``ratio``, the original reason code/label and (when it was derived from a
  withheld read) ``required``;
* ``shortfall_by_from`` amounts are ``None`` for withheld payers;
* a restricted ``attestation:<digest>`` condition read only exposes its
  status string (never a claim, case, material or working paper) to readers
  of the contract; non-readers keep ``insufficient_permission``;
* old events without evidence stay on the explicit ``unknown`` path - missing
  evidence is never turned into a fabricated redaction or value.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from ifrontier.infra.sqlite.contracts import get_contract as _get_contract_record
from ifrontier.services.account_authority import (
    account_readable_by,
    normalize_account,
    normalize_identity,
)

REDACTED = "insufficient_permission"
_REDACTED_BASIS = "withheld: observer lacks read access to this reference"
_REDACTED_LABEL = "无权查看可用量原因（insufficient_permission）"
_REDACTED_REASON_LABEL = "权限不足，未披露可用量原因"

_PUBLIC_REF_PREFIXES = ("price:",)
_CONTRACT_STATUS_PREFIX = "contract.status:"
_CONTRACT_RUNS_PREFIX = "contract.runs:"
_ATTESTATION_REF_PREFIX = "attestation:"


# ---------------------------------------------------------------------------
# Contract readability (current parties, not historical actors)
# ---------------------------------------------------------------------------


def _row_contract_tokens(row: Any) -> Set[str]:
    tokens: Set[str] = set()
    if row is None:
        return tokens
    values: List[Any] = []
    for attr in (
        "parties",
        "required_signers",
        "invited_parties",
        "signed_parties",
    ):
        try:
            values.extend(list(getattr(row, attr, None) or []))
        except TypeError:
            continue
    values.append(getattr(row, "creator_id", None))
    for value in values:
        norm = normalize_identity(value)
        if norm:
            tokens.add(norm)
    return tokens


def _archive_contract_tokens(events: Sequence[Dict[str, Any]]) -> Set[str]:
    """Readable identities for archives whose contract row is gone.

    Only identities that the lifecycle itself grants standing are accepted:
    creation parties/required signers/creator, actual signers, joiners and
    invitees.  Historical actors such as ``invited_by``, ``terminated_by``, or
    proposal proposers/approvers are deliberately *not* promoted to readers.
    """

    tokens: Set[str] = set()
    for event in events or []:
        if not isinstance(event, dict):
            continue
        payload = event.get("payload") or {}
        if not isinstance(payload, dict):
            payload = {}
        ltype = str(event.get("logical_type") or "").strip().lower()
        if not ltype:
            raw_type = str(event.get("event_type") or "").strip().lower()
            ltype = raw_type.replace("_", ".", 1) if "_" in raw_type and "." not in raw_type else raw_type
        if ltype == "contract.created":
            for key in ("parties", "required_signers"):
                values = payload.get(key)
                if isinstance(values, list):
                    for value in values:
                        norm = normalize_identity(value)
                        if norm:
                            tokens.add(norm)
            actor = event.get("actor") or {}
            creator = actor.get("user_id") or actor.get("agent_id") if isinstance(actor, dict) else None
            norm = normalize_identity(creator)
            if norm and not norm.startswith("system:"):
                tokens.add(norm)
        elif ltype == "contract.signed":
            norm = normalize_identity(payload.get("signer"))
            if norm:
                tokens.add(norm)
        elif ltype == "contract.joined":
            norm = normalize_identity(payload.get("joiner"))
            if norm:
                tokens.add(norm)
        elif ltype == "contract.invited":
            # Invitees may read the terms while deciding whether to sign;
            # the inviter is not granted access merely by inviting.
            norm = normalize_identity(payload.get("invitee"))
            if norm:
                tokens.add(norm)
    return tokens


def contract_readable_by(
    observer: Any,
    contract_id: Any = None,
    *,
    row: Any = None,
    events: Optional[Sequence[Dict[str, Any]]] = None,
) -> bool:
    """Whether ``observer`` may read this contract's terms and receipts.

    When the current contract row exists its current ``parties``,
    ``required_signers``, ``invited_parties``, ``signed_parties`` and
    ``creator_id`` are authoritative.  Only a missing row falls back to the
    archived lifecycle events.
    """

    obs = normalize_identity(observer)
    if not obs:
        return False
    if row is not None:
        return obs in _row_contract_tokens(row)
    if events:
        return obs in _archive_contract_tokens(events)
    cid = str(contract_id or "").strip()
    if not cid:
        return False
    try:
        fetched = _get_contract_record(cid)
    except Exception:
        fetched = None
    if fetched is None:
        return False
    return obs in _row_contract_tokens(fetched)


# ---------------------------------------------------------------------------
# Reference parsing / authorization
# ---------------------------------------------------------------------------


def _ref_parts(ref: Any) -> Tuple[str, Optional[str], Optional[str]]:
    text = str(ref or "")
    if text.startswith("cash:"):
        return "cash", text[len("cash:") :], None
    if text.startswith("pos:"):
        rest = text[len("pos:") :]
        if ":" not in rest:
            return "pos", rest, None
        account, symbol = rest.rsplit(":", 1)
        return "pos", account, symbol
    if text.startswith(_CONTRACT_STATUS_PREFIX):
        rest = text[len(_CONTRACT_STATUS_PREFIX) :]
        return "contract.status", rest.split(":", 1)[0], None
    if text.startswith(_CONTRACT_RUNS_PREFIX):
        rest = text[len(_CONTRACT_RUNS_PREFIX) :]
        if ":" not in rest:
            return "contract.runs", None, None
        cid, rule_id = rest.split(":", 1)
        return "contract.runs", cid, rule_id
    if text.startswith(_ATTESTATION_REF_PREFIX):
        # Restricted attestation result status (design 18 E01 §5): the value
        # recorded in condition evidence is only ACCEPTED / NOT_* — a status
        # for the contract's own declared binding, never the statement itself.
        rest = text[len(_ATTESTATION_REF_PREFIX) :]
        return "attestation", rest, None
    if _PUBLIC_REF_PREFIXES and any(text.startswith(prefix) for prefix in _PUBLIC_REF_PREFIXES):
        return "public", text, None
    return "unknown", None, None


def refs_in_expression(node: Any) -> List[str]:
    """Collect variable references from a condition/operand expression."""

    found: List[str] = []
    seen: Set[str] = set()

    def add(value: Any) -> None:
        if isinstance(value, str) and value and value not in seen:
            seen.add(value)
            found.append(value)

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            if isinstance(value.get("var"), str):
                add(value["var"])
            if value.get("op") == "var":
                args = value.get("args")
                if isinstance(args, str):
                    add(args)
                elif isinstance(args, list) and len(args) == 1 and isinstance(args[0], str):
                    add(args[0])
                elif isinstance(args, dict) and isinstance(args.get("var"), str):
                    add(args["var"])
            if isinstance(value.get("ref"), str):
                add(value["ref"])
            refs = value.get("refs")
            if isinstance(refs, list):
                for item in refs:
                    add(item)
            for key, item in value.items():
                if key in {"ref", "refs"}:
                    continue
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(node)
    return found


def comparison_refs(item: Any) -> List[str]:
    if not isinstance(item, dict):
        return []
    found: List[str] = []
    seen: Set[str] = set()
    for key in ("left", "right"):
        for ref in refs_in_expression(item.get(key)):
            if ref not in seen:
                seen.add(ref)
                found.append(ref)
    for key in ("ref",):
        value = item.get(key)
        if isinstance(value, str) and value not in seen:
            seen.add(value)
            found.append(value)
    refs = item.get("refs")
    if isinstance(refs, list):
        for value in refs:
            if isinstance(value, str) and value not in seen:
                seen.add(value)
                found.append(value)
    return found


def _all_refs(node: Any) -> List[str]:
    return refs_in_expression(node)


class EvidenceAccess:
    """Authorization decisions for one observer and one contract context."""

    def __init__(
        self,
        observer: Any,
        *,
        contract_id: Any = None,
        row: Any = None,
        events: Optional[Sequence[Dict[str, Any]]] = None,
    ) -> None:
        self.observer = normalize_identity(observer)
        self.contract_id = str(contract_id or "").strip()
        self._row = row
        self._events = list(events or [])
        self._account_cache: Dict[str, bool] = {}
        self._contract_cache: Dict[str, bool] = {}
        self._ref_cache: Dict[str, bool] = {}
        self.redacted = False

    def mark_redacted(self) -> None:
        self.redacted = True

    def account_authorized(self, account: Any) -> bool:
        aid = normalize_account(account)
        if not aid:
            return False
        cached = self._account_cache.get(aid)
        if cached is None:
            cached = bool(account_readable_by(self.observer, aid))
            self._account_cache[aid] = cached
        return cached

    def contract_authorized(self, contract_id: Any) -> bool:
        cid = str(contract_id or "").strip()
        if not cid:
            return False
        cached = self._contract_cache.get(cid)
        if cached is not None:
            return cached
        if cid == self.contract_id:
            allowed = contract_readable_by(
                self.observer, cid, row=self._row, events=self._events if self._row is None else None
            )
        else:
            allowed = contract_readable_by(self.observer, cid)
        self._contract_cache[cid] = bool(allowed)
        return bool(allowed)

    def ref_authorized(self, ref: Any) -> bool:
        text = str(ref or "")
        if not text:
            return False
        cached = self._ref_cache.get(text)
        if cached is not None:
            return cached
        kind, first, _second = _ref_parts(text)
        if kind in {"cash", "pos"}:
            allowed = self.account_authorized(first)
        elif kind in {"contract.status", "contract.runs"}:
            allowed = self.contract_authorized(first) if first else False
        elif kind == "attestation":
            # Contract parties (readers of this contract) may see the condition
            # status and comparison; everyone else keeps the existing
            # insufficient_permission redaction.  No working-paper or claim
            # lookup happens here.
            allowed = self.contract_authorized(self.contract_id) if self.contract_id else False
        elif kind == "public":
            allowed = True
        else:
            allowed = False
        self._ref_cache[text] = bool(allowed)
        return bool(allowed)

    def refs_authorized(self, refs: Iterable[Any]) -> bool:
        for ref in refs:
            if not self.ref_authorized(ref):
                return False
        return True

    # Convenience wrappers so explanation modules can keep one access object.
    def redact_condition_block(self, condition: Any) -> Any:
        return redact_condition_block(condition, self)

    def redact_transfer_evidence(
        self,
        data: Any,
        *,
        required_allowed: Optional[Set[Tuple[str, str, str]]] = None,
    ) -> Any:
        return redact_transfer_evidence(data, self, required_allowed=required_allowed)

    def redact_default_evidence(
        self,
        view: Any,
        *,
        transfer_evidence: Any,
        required_allowed: Optional[Set[Tuple[str, str, str]]] = None,
    ) -> Any:
        return redact_default_evidence(
            view,
            self,
            transfer_evidence=transfer_evidence,
            required_allowed=required_allowed,
        )

    def redact_formula(self, formula: Any, *, transfer_evidence: Any) -> Any:
        return redact_formula(formula, self, transfer_evidence=transfer_evidence)


# ---------------------------------------------------------------------------
# Small numeric formatting helpers for redacted narrative sentences
# ---------------------------------------------------------------------------


def _finite(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def _fmt(value: Any) -> str:
    number = _finite(value)
    if number is None:
        return "未知"
    if abs(number) < 1e-9:
        return "0"
    if abs(number - round(number)) < 1e-9:
        return str(int(round(number)))
    return f"{number:.6f}".rstrip("0").rstrip(".")


# ---------------------------------------------------------------------------
# Read lists / shortfall maps
# ---------------------------------------------------------------------------


def _redact_reads(reads: Any, access: EvidenceAccess) -> Tuple[List[Any], bool]:
    out: List[Any] = []
    any_redacted = False
    if not isinstance(reads, list):
        return out, False
    for item in reads:
        if not isinstance(item, dict):
            out.append(copy.deepcopy(item))
            continue
        ref = item.get("ref")
        if ref is None or access.ref_authorized(ref):
            out.append(copy.deepcopy(item))
            continue
        any_redacted = True
        access.mark_redacted()
        new = copy.deepcopy(item)
        new["value"] = None
        new["value_status"] = REDACTED
        new["permission"] = REDACTED
        new["redacted"] = True
        out.append(new)
    return out, any_redacted


def _redact_shortfall_map(
    shortfalls: Any, access: EvidenceAccess
) -> Tuple[Any, Dict[str, str], Set[str]]:
    if not isinstance(shortfalls, dict):
        return shortfalls, {}, set()
    out: Dict[str, Any] = {}
    statuses: Dict[str, str] = {}
    redacted_from: Set[str] = set()
    for from_id, items in shortfalls.items():
        if access.account_authorized(from_id):
            out[from_id] = copy.deepcopy(items)
            continue
        redacted_from.add(normalize_account(from_id))
        if isinstance(items, dict):
            out[from_id] = {key: None for key in items}
        else:
            out[from_id] = None
        statuses[str(from_id)] = REDACTED
    return out, statuses, redacted_from


def _unauthorized_payers(
    transfer_evidence: Any, access: EvidenceAccess
) -> Set[str]:
    found: Set[str] = set()
    if not isinstance(transfer_evidence, dict):
        return found
    availability = transfer_evidence.get("availability")
    if isinstance(availability, list):
        for item in availability:
            if isinstance(item, dict) and item.get("from") is not None:
                if not access.account_authorized(item.get("from")):
                    found.add(normalize_account(item.get("from")))
    shortfalls = transfer_evidence.get("shortfall_by_from")
    if isinstance(shortfalls, dict):
        for from_id in shortfalls:
            if not access.account_authorized(from_id):
                found.add(normalize_account(from_id))
    scaled = transfer_evidence.get("scaled_legs")
    if isinstance(scaled, list):
        for item in scaled:
            if isinstance(item, dict) and item.get("from") is not None:
                if not access.account_authorized(item.get("from")):
                    found.add(normalize_account(item.get("from")))
    return found


# ---------------------------------------------------------------------------
# transfer_evidence redaction (shared by explanations and rule_events)
# ---------------------------------------------------------------------------


def redact_transfer_evidence(
    data: Any,
    access: EvidenceAccess,
    *,
    required_allowed: Optional[Set[Tuple[str, str, str]]] = None,
) -> Any:
    """Redact recorded execution/transfer evidence for one observer.

    ``required_allowed`` is the set of ``(from, asset_type, symbol)`` groups
    whose formula obligation is already proven from the terms or from reads
    this observer may see.  For groups outside that set, ``required`` itself is
    withheld because it may have been computed from a private read.  When the
    caller has no clause snapshot (the HTTP event payload), a conservative
    payload-level rule is used: any withheld quantity read withholds every
    ``required`` value.
    """

    if not isinstance(data, dict):
        return data
    out = copy.deepcopy(data)
    any_redaction = False
    redacted_from: Set[str] = set()

    raw_quantity_reads = data.get("quantity_reads")
    quantity_reads_out: List[Any] = []
    any_redacted_quantity_read = False
    if isinstance(raw_quantity_reads, list):
        for item in raw_quantity_reads:
            if not isinstance(item, dict):
                quantity_reads_out.append(copy.deepcopy(item))
                continue
            new_item = copy.deepcopy(item)
            reads = item.get("reads")
            if isinstance(reads, list):
                new_reads, bad = _redact_reads(reads, access)
                new_item["reads"] = new_reads
                if bad:
                    any_redacted_quantity_read = True
                    any_redaction = True
                    new_item["quantity"] = None
                    new_item["quantity_status"] = REDACTED
                    new_item["permission"] = REDACTED
                    new_item["redacted"] = True
            quantity_reads_out.append(new_item)
        if "quantity_reads" in out:
            out["quantity_reads"] = quantity_reads_out

    if required_allowed is None:
        # No clause mapping available (raw event payload): if any computed
        # quantity depended on a withheld read, required may equal that
        # quantity, so withhold every required value.
        effective_required_allowed: Optional[Set[Tuple[str, str, str]]] = (
            set() if any_redacted_quantity_read else None
        )
    else:
        effective_required_allowed = set(required_allowed)

    raw_availability = data.get("availability")
    availability_out: List[Any] = []
    if isinstance(raw_availability, list):
        for item in raw_availability:
            if not isinstance(item, dict):
                availability_out.append(copy.deepcopy(item))
                continue
            from_id = item.get("from")
            group = (
                normalize_account(from_id),
                str(item.get("asset_type") or "").upper(),
                str(item.get("symbol") or ""),
            )
            authorized = access.account_authorized(from_id)
            allowed = effective_required_allowed is None or group in effective_required_allowed
            new_item = copy.deepcopy(item)
            if not allowed and "required" in new_item:
                new_item["required"] = None
                new_item["required_status"] = REDACTED
                any_redaction = True
                access.mark_redacted()
            if not authorized:
                redacted_from.add(normalize_account(from_id))
                any_redaction = True
                access.mark_redacted()
                new_item["available"] = None
                new_item["ratio"] = None
                new_item["reason"] = REDACTED
                new_item["permission"] = REDACTED
                new_item["redacted"] = True
                if "label" in new_item:
                    new_item["label"] = _REDACTED_LABEL
            availability_out.append(new_item)
        if "availability" in out:
            out["availability"] = availability_out

    raw_shortfall = data.get("shortfall_by_from")
    if isinstance(raw_shortfall, dict):
        new_short, short_statuses, short_from = _redact_shortfall_map(raw_shortfall, access)
        out["shortfall_by_from"] = new_short
        if short_statuses:
            out["shortfall_by_from_status"] = short_statuses
            redacted_from.update(short_from)
            any_redaction = True
            access.mark_redacted()

    # Aggregate ratios can equal a withheld payer's available/required ratio.
    # If any payer contributing to availability/shortfall/scaled legs is
    # withheld, hide the raw/global ratios; the contract outcome fill_ratio
    # stays visible.
    withheld_payers = set(redacted_from) | _unauthorized_payers(data, access)
    if withheld_payers:
        redacted_from.update(withheld_payers)
        for key in ("raw_global_ratio", "global_ratio"):
            if key in out:
                out[key] = None
                out[f"{key}_status"] = REDACTED
        out["ratios_status"] = REDACTED
        any_redaction = True
        access.mark_redacted()

    # formula_reads_by_spec (explanation block only) carries the same reads.
    specs = data.get("formula_reads_by_spec")
    if isinstance(specs, dict):
        new_specs: Dict[Any, Any] = {}
        for index, spec in specs.items():
            if not isinstance(spec, dict):
                new_specs[index] = copy.deepcopy(spec)
                continue
            new_spec = copy.deepcopy(spec)
            reads = spec.get("reads")
            if isinstance(reads, list):
                new_reads, bad = _redact_reads(reads, access)
                new_spec["reads"] = new_reads
                if bad:
                    new_spec["permission"] = REDACTED
                    new_spec["redacted"] = True
                    any_redaction = True
                    access.mark_redacted()
            new_specs[index] = new_spec
        out["formula_reads_by_spec"] = new_specs

    if any_redaction:
        out["permission"] = REDACTED
        out["redacted"] = True
        if redacted_from:
            out["redacted_from"] = sorted(redacted_from)
        note = out.get("note")
        if isinstance(note, str) and REDACTED not in note:
            out["note"] = note + " 部分账户的原始读值/可用量/缺口因权限不足已脱敏（insufficient_permission）。"
    return out


# ---------------------------------------------------------------------------
# condition redaction
# ---------------------------------------------------------------------------


def _redact_comparison(item: Any, access: EvidenceAccess) -> Tuple[Any, bool]:
    if not isinstance(item, dict):
        return copy.deepcopy(item), False
    refs = comparison_refs(item)
    if not refs or access.refs_authorized(refs):
        return copy.deepcopy(item), False
    new = copy.deepcopy(item)
    changed = False
    for side in ("left", "right"):
        view = new.get(side)
        if isinstance(view, dict) and "value" in view:
            view["value"] = None
            view["value_status"] = REDACTED
            view["permission"] = REDACTED
            view["redacted"] = True
            changed = True
    for key in ("left_value", "right_value"):
        if key in new:
            new[key] = None
            changed = True
    if "result" in new and new.get("result") is not None:
        new["result"] = None
        changed = True
    if changed:
        new["permission"] = REDACTED
        new["redacted"] = True
        access.mark_redacted()
    return new, changed


def redact_condition_block(condition: Any, access: EvidenceAccess) -> Any:
    """Redact an execution explanation's ``condition`` block."""

    if not isinstance(condition, dict):
        return condition
    out = copy.deepcopy(condition)
    any_redaction = False

    readings_out: List[Any] = []
    raw_readings = condition.get("readings")
    if isinstance(raw_readings, list):
        for item in raw_readings:
            if not isinstance(item, dict) or item.get("ref") is None:
                readings_out.append(copy.deepcopy(item))
                continue
            ref = item.get("ref")
            if access.ref_authorized(ref):
                readings_out.append(copy.deepcopy(item))
                continue
            value = item.get("value")
            status = item.get("value_status")
            if value is not None or status in {"recorded", "proven"}:
                new_item = {
                    "ref": ref,
                    "value": None,
                    "value_status": REDACTED,
                    "basis": _REDACTED_BASIS,
                    "permission": REDACTED,
                    "redacted": True,
                }
                if "in_expression" in item:
                    new_item["in_expression"] = item.get("in_expression")
                readings_out.append(new_item)
                any_redaction = True
                access.mark_redacted()
            else:
                # Old archive / unrecorded read: stay honestly unknown.
                readings_out.append(copy.deepcopy(item))
        if "readings" in out:
            out["readings"] = readings_out

    raw_recorded_reads = condition.get("recorded_reads")
    if isinstance(raw_recorded_reads, list):
        records_out: List[Any] = []
        for item in raw_recorded_reads:
            if not isinstance(item, dict):
                records_out.append(copy.deepcopy(item))
                continue
            ref = item.get("ref")
            if ref is None or access.ref_authorized(ref):
                records_out.append(copy.deepcopy(item))
                continue
            records_out.append(
                {
                    "ref": ref,
                    "value": None,
                    "value_status": REDACTED,
                    "permission": REDACTED,
                    "redacted": True,
                }
            )
            any_redaction = True
            access.mark_redacted()
        if "recorded_reads" in out:
            out["recorded_reads"] = records_out

    for key in ("recorded_comparisons", "comparisons"):
        raw = condition.get(key)
        if not isinstance(raw, list):
            continue
        comparisons_out: List[Any] = []
        for item in raw:
            new_item, changed = _redact_comparison(item, access)
            comparisons_out.append(new_item)
            if changed:
                any_redaction = True
        if key in out:
            out[key] = comparisons_out

    raw_constraints = condition.get("read_constraints")
    if isinstance(raw_constraints, list):
        constraints_out: List[Any] = []
        for item in raw_constraints:
            if not isinstance(item, dict):
                constraints_out.append(copy.deepcopy(item))
                continue
            ref = item.get("ref")
            if ref is None or access.ref_authorized(ref):
                constraints_out.append(copy.deepcopy(item))
                continue
            constraints_out.append(
                {
                    "ref": ref,
                    "permission": REDACTED,
                    "redacted": True,
                    "note": "该约束由未授权变量推导，已脱敏。",
                }
            )
            any_redaction = True
            access.mark_redacted()
        if "read_constraints" in out:
            out["read_constraints"] = constraints_out

    raw_conflicts = condition.get("conflicts")
    if isinstance(raw_conflicts, list):
        conflicts_out: List[Any] = []
        for item in raw_conflicts:
            if not isinstance(item, dict):
                conflicts_out.append(copy.deepcopy(item))
                continue
            refs = _all_refs(item)
            if refs and not access.refs_authorized(refs):
                conflicts_out.append(
                    {
                        "code": item.get("code"),
                        "permission": REDACTED,
                        "redacted": True,
                    }
                )
                any_redaction = True
                access.mark_redacted()
            else:
                conflicts_out.append(copy.deepcopy(item))
        if "conflicts" in out:
            out["conflicts"] = conflicts_out

    if any_redaction:
        notes = out.get("notes")
        note_text = "部分变量读值/比较结果因观察者无相应账户或引用合同读取权限，已脱敏（insufficient_permission）。"
        if isinstance(notes, list):
            if note_text not in notes:
                notes.append(note_text)
        out["permission"] = REDACTED
        out["redacted"] = True

    return out


def redact_condition_evidence(condition_evidence: Any, access: EvidenceAccess) -> Any:
    """Redact raw ``condition_evidence`` (rule_events payload and explainer)."""

    if not isinstance(condition_evidence, dict):
        return condition_evidence
    out = copy.deepcopy(condition_evidence)
    any_redaction = False

    reads = condition_evidence.get("reads")
    if isinstance(reads, list):
        reads_out: List[Any] = []
        for item in reads:
            if not isinstance(item, dict) or item.get("ref") is None:
                reads_out.append(copy.deepcopy(item))
                continue
            ref = item.get("ref")
            if access.ref_authorized(ref):
                reads_out.append(copy.deepcopy(item))
                continue
            reads_out.append(
                {
                    "ref": ref,
                    "value": None,
                    "value_status": REDACTED,
                    "permission": REDACTED,
                    "redacted": True,
                }
            )
            any_redaction = True
            access.mark_redacted()
        out["reads"] = reads_out

    comparisons = condition_evidence.get("comparisons")
    if isinstance(comparisons, list):
        comparisons_out: List[Any] = []
        for item in comparisons:
            new_item, changed = _redact_comparison(item, access)
            comparisons_out.append(new_item)
            if changed:
                any_redaction = True
        out["comparisons"] = comparisons_out

    if any_redaction:
        out["permission"] = REDACTED
        out["redacted"] = True
    return out


# ---------------------------------------------------------------------------
# default_evidence redaction
# ---------------------------------------------------------------------------


def redact_default_evidence(
    view: Any,
    access: EvidenceAccess,
    *,
    transfer_evidence: Any,
    required_allowed: Optional[Set[Tuple[str, str, str]]] = None,
) -> Any:
    """Redact why-a-default happened: reasons, availability and shortfall."""

    if not isinstance(view, dict) or not view.get("present"):
        return view
    if required_allowed is None:
        required_allowed = set()
    effective_allowed: Optional[Set[Tuple[str, str, str]]] = set(required_allowed)

    out = copy.deepcopy(view)
    any_redaction = False
    redacted_reasons: List[Dict[str, Any]] = []
    redacted_from: Set[str] = set()

    raw_reasons = view.get("reasons")
    reasons_out: List[Dict[str, Any]] = []
    if isinstance(raw_reasons, list):
        for item in raw_reasons:
            if not isinstance(item, dict):
                continue
            from_id = item.get("from")
            if access.account_authorized(from_id):
                reasons_out.append(copy.deepcopy(item))
                continue
            group = (
                normalize_account(from_id),
                str(item.get("asset_type") or "").upper(),
                str(item.get("symbol") or ""),
            )
            allowed = group in (effective_allowed or set())
            new_item = copy.deepcopy(item)
            if not allowed:
                new_item["required"] = None
                new_item["required_status"] = REDACTED
            new_item["available"] = None
            new_item["ratio"] = None
            new_item["reason"] = REDACTED
            new_item["label"] = _REDACTED_LABEL
            new_item["permission"] = REDACTED
            new_item["redacted"] = True
            reasons_out.append(new_item)
            redacted_reasons.append(new_item)
            redacted_from.add(normalize_account(from_id))
            any_redaction = True
            access.mark_redacted()
        out["reasons"] = reasons_out

    non_ok = [
        item
        for item in reasons_out
        if not item.get("redacted") and item.get("reason") and item.get("reason") != "ok"
    ]
    label_by_code: Dict[str, str] = {}
    for item in reasons_out:
        code = item.get("reason")
        if code and not item.get("redacted"):
            label_by_code.setdefault(str(code), str(item.get("label") or code))
    codes = sorted({str(item["reason"]) for item in non_ok})
    if redacted_reasons:
        codes = sorted(set(codes) | {REDACTED})
    labels = [label_by_code.get(code, _REDACTED_REASON_LABEL if code == REDACTED else code) for code in codes]
    out["reason_codes"] = codes
    out["reason_labels"] = labels

    shortfalls = view.get("shortfall_by_from")
    if isinstance(shortfalls, dict):
        new_short, short_statuses, short_from = _redact_shortfall_map(shortfalls, access)
        out["shortfall_by_from"] = new_short
        if short_statuses:
            out["shortfall_by_from_status"] = short_statuses
            redacted_from.update(short_from)
            any_redaction = True
            access.mark_redacted()

    if redacted_from:
        for key in ("raw_global_ratio", "global_ratio"):
            if key in out:
                out[key] = None
                out[f"{key}_status"] = REDACTED
        out["ratios_status"] = REDACTED
        any_redaction = True
        access.mark_redacted()

    if not any_redaction:
        return out

    # Rebuild the narrative so no withheld reason code/label/amount survives in
    # the summary sentence.  Stable across worlds that differ only in withheld
    # private balances.
    default_occurred = bool(out.get("default_occurred"))
    fill_ratio = out.get("fill_ratio")
    policy_causes = out.get("policy_causes") or []
    policy_labels = out.get("policy_cause_labels") or []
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
        if redacted_reasons:
            parts.append("部分账户的可用量原因因权限不足未披露（insufficient_permission）")
        if policy_causes:
            parts.append("策略原因：" + "；".join(str(label) for label in policy_labels))
        if not non_ok and not redacted_reasons and not policy_causes:
            parts.append("执行记录中的可用量原因均为 ok，且未见策略原因；需检查证据完整")
        parts.append(f"fill_ratio={_fmt(fill_ratio)}")
        out["summary"] = "。".join(parts) + "。"
    elif non_ok:
        out["summary"] = "可用量记录含非 ok 原因，但本次未发生默认缩放。"
        if redacted_reasons:
            out["summary"] += "部分账户的可用量原因因权限不足未披露（insufficient_permission）。"
    elif redacted_reasons:
        out["summary"] = (
            "执行记录中的部分可用量原因因权限不足未披露（insufficient_permission）；"
            "本次未发生默认缩放。"
        )
    else:
        out["summary"] = "执行记录未显示违约原因（未发生默认缩放，可用量记录均为 ok 或为空）。"

    out["permission"] = REDACTED
    out["redacted"] = True
    out["redacted_from"] = sorted(redacted_from)
    note = out.get("note")
    if isinstance(note, str) and REDACTED not in note:
        out["note"] = note + " 部分账户的可用量原因/缺口因权限不足已脱敏（insufficient_permission）。"
    return out


# ---------------------------------------------------------------------------
# formula redaction
# ---------------------------------------------------------------------------


def _group_key(item: Any) -> Tuple[str, str, str]:
    if not isinstance(item, dict):
        return ("", "", "")
    return (
        normalize_account(item.get("from")),
        str(item.get("asset_type") or "").upper(),
        str(item.get("symbol") or ""),
    )


def _redact_shortfall_event_view(
    shortfall_event: Any, access: EvidenceAccess
) -> Tuple[Any, bool]:
    if not isinstance(shortfall_event, dict):
        return shortfall_event, False
    out = copy.deepcopy(shortfall_event)
    any_redaction = False
    entries = shortfall_event.get("by_group")
    if isinstance(entries, list):
        new_entries: List[Any] = []
        for item in entries:
            if not isinstance(item, dict):
                new_entries.append(copy.deepcopy(item))
                continue
            group = _group_key(item)
            if access.account_authorized(group[0]):
                new_entries.append(copy.deepcopy(item))
                continue
            new_item = copy.deepcopy(item)
            new_item["quantity"] = None
            new_item["quantity_status"] = REDACTED
            new_item["permission"] = REDACTED
            new_item["redacted"] = True
            new_entries.append(new_item)
            any_redaction = True
            access.mark_redacted()
        out["by_group"] = new_entries
    if any_redaction:
        out["cash_total"] = None
        out["cash_total_status"] = REDACTED
        out["permission"] = REDACTED
        out["redacted"] = True
    return out, any_redaction


def redact_formula(
    formula: Any,
    access: EvidenceAccess,
    *,
    transfer_evidence: Any,
) -> Any:
    """Redact formula obligations/legs/shortfalls for one observer."""

    if not isinstance(formula, dict):
        return formula
    out = copy.deepcopy(formula)
    source = str(formula.get("source") or "")
    from_transfer_evidence = source == "transfer_evidence"
    any_redaction = False

    legs = out.get("legs")
    redacted_leg_indices: Set[int] = set()
    if isinstance(legs, list):
        for index, leg in enumerate(legs):
            if not isinstance(leg, dict):
                continue
            reads = leg.get("reads")
            if not isinstance(reads, list):
                continue
            new_reads, bad = _redact_reads(reads, access)
            leg["reads"] = new_reads
            if not bad:
                continue
            any_redaction = True
            status = str(leg.get("formula_status") or "")
            if status != "known_from_terms":
                leg["formula_quantity"] = None
                leg["formula_status"] = REDACTED
                leg["basis"] = "withheld: formula quantity depends on a reference the observer cannot read"
                redacted_leg_indices.add(index)
            leg["permission"] = REDACTED
            leg["redacted"] = True

    by_group = out.get("by_group")
    redacted_groups: Set[Tuple[str, str, str]] = set()
    if isinstance(by_group, list):
        # Map legs by group for dependency checks.
        group_legs: Dict[Tuple[str, str, str], List[Tuple[int, Dict[str, Any]]]] = {}
        if isinstance(legs, list):
            for index, leg in enumerate(legs):
                if not isinstance(leg, dict) or not leg.get("group"):
                    continue
                group = tuple(str(part) if part is not None else "" for part in leg.get("group"))
                group_legs.setdefault(group, []).append((index, leg))
        for entry in by_group:
            if not isinstance(entry, dict):
                continue
            group = _group_key(entry)
            leg_items = group_legs.get(group, [])
            redact_group = False
            if any(index in redacted_leg_indices for index, _leg in leg_items):
                redact_group = True
            if leg_items and any(leg.get("formula_quantity") is None for _index, leg in leg_items):
                redact_group = True
            if not leg_items and not access.account_authorized(group[0]):
                redact_group = True
            basis = str(entry.get("basis") or "")
            if (
                not from_transfer_evidence
                and not access.account_authorized(group[0])
                and any(token in basis for token in ("shortfall", "default_", "paid_over_fill"))
            ):
                # Old event: required was recovered from shortfall_by_from.
                redact_group = True
            if redact_group:
                redacted_groups.add(group)
                entry["quantity"] = None
                entry["basis"] = (
                    "withheld: observer lacks read access, or the quantity depends on a withheld reference"
                )
                entry["consistent"] = False
                entry["permission"] = REDACTED
                entry["redacted"] = True
                any_redaction = True
                access.mark_redacted()
            if (
                entry.get("shortfall_event") is not None
                and not access.account_authorized(group[0])
            ):
                entry["shortfall_event"] = None
                entry["shortfall_event_status"] = REDACTED
                any_redaction = True
                access.mark_redacted()

    if redacted_groups:
        known_any = any(
            isinstance(entry, dict) and entry.get("quantity") is not None
            for entry in by_group or []
        )
        out["status"] = "partial" if known_any else "unknown"
        out["cash_total"] = None
        out["by_asset"] = {}
        out["shortfall_vs_actual"] = None
    elif redacted_leg_indices:
        # Defensive: a leg quantity was withheld but no group matched it (e.g.
        # malformed by_group).  Never leave an aggregate that may include it.
        out["status"] = "unknown"
        out["cash_total"] = None
        out["by_asset"] = {}
        out["shortfall_vs_actual"] = None

    # Legs in a redacted group may still carry a group-derived quantity (e.g.
    # old event default recovered from shortfall_by_from).
    if isinstance(legs, list) and (redacted_groups or redacted_leg_indices):
        for index, leg in enumerate(legs):
            if not isinstance(leg, dict):
                continue
            group = tuple(str(part) if part is not None else "" for part in leg.get("group") or ())
            # A leg's ``group_formula_total`` is the group obligation; when the
            # group/leg depends on a withheld read it must be withheld too,
            # otherwise the private required amount leaks next to the redacted
            # formula_quantity.
            if group in redacted_groups or index in redacted_leg_indices:
                if leg.get("group_formula_total") is not None:
                    leg["group_formula_total"] = None
                    leg["group_formula_total_status"] = REDACTED
                    leg["permission"] = REDACTED
                    leg["redacted"] = True
                    any_redaction = True
                    access.mark_redacted()
            if group not in redacted_groups:
                continue
            status = str(leg.get("formula_status") or "")
            if status in {"known_from_terms", "recorded_from_scaled_legs_full_fill"}:
                continue
            if status == "derived_from_group_total" or not from_transfer_evidence:
                leg["formula_quantity"] = None
                leg["formula_status"] = REDACTED
                leg["basis"] = "withheld: group formula amount is withheld from this observer"
                leg["permission"] = REDACTED
                leg["redacted"] = True
                any_redaction = True
                access.mark_redacted()

    # shortfall_vs_actual: computed formula-minus-actual per payer; withhold
    # amounts for payers the observer cannot read.
    shortfall_vs_actual = out.get("shortfall_vs_actual")
    if isinstance(shortfall_vs_actual, dict):
        entries = shortfall_vs_actual.get("by_group")
        changed = False
        if isinstance(entries, list):
            new_entries: List[Any] = []
            for item in entries:
                if not isinstance(item, dict):
                    new_entries.append(copy.deepcopy(item))
                    continue
                group = _group_key(item)
                if access.account_authorized(group[0]):
                    new_entries.append(copy.deepcopy(item))
                    continue
                new_item = copy.deepcopy(item)
                new_item["quantity"] = None
                new_item["quantity_status"] = REDACTED
                new_item["permission"] = REDACTED
                new_item["redacted"] = True
                new_entries.append(new_item)
                changed = True
            shortfall_vs_actual["by_group"] = new_entries
        if changed:
            shortfall_vs_actual["cash_total"] = None
            shortfall_vs_actual["cash_total_status"] = REDACTED
            shortfall_vs_actual["quantity_total_by_asset"] = {}
            shortfall_vs_actual["permission"] = REDACTED
            shortfall_vs_actual["redacted"] = True
            any_redaction = True
            access.mark_redacted()

    shortfall_event = out.get("shortfall_event")
    if shortfall_event is not None:
        new_short, short_changed = _redact_shortfall_event_view(shortfall_event, access)
        out["shortfall_event"] = new_short
        if short_changed:
            any_redaction = True

    if not any_redaction and not redacted_groups:
        return out

    # Notes may contain group labels/amounts recovered from withheld
    # shortfall figures; replace them with a stable redaction-safe note set.
    if any_redaction:
        if from_transfer_evidence:
            out["notes"] = [
                "公式应付来自执行记录的 transfer_evidence.quantity_reads 与 availability.required；"
                "未用当前余额或条款重算公式金额。",
                "部分读值/可用量/缺口因观察者权限不足已脱敏（insufficient_permission）；"
                "相关条目数量保持不变，原值未披露。",
            ]
        else:
            out["notes"] = [
                "执行路径公式应付按其可证范围给出；部分读值/缺口因观察者权限不足已脱敏"
                "（insufficient_permission），未披露原值。",
            ]
        out["permission"] = REDACTED
        out["redacted"] = True
    return out


# ---------------------------------------------------------------------------
# Raw rule_executed payload redaction (HTTP rule_events compatibility)
# ---------------------------------------------------------------------------


def redact_rule_executed_payload(
    payload: Any,
    observer: Any,
    *,
    contract_id: Any = None,
) -> Any:
    """Redact one ``contract.rule_executed`` payload for an observer.

    Outcome fields (``executed``, ``evaluated``, overall ``condition_evidence
    .result``, ``fill_ratio``, ``scaled_legs``) stay; private readings,
    availability reasons and shortfall amounts follow the same policy as the
    explanation services.  ``observer=None`` (compatibility mode without a
    token) withholds every private account reading.
    """

    if not isinstance(payload, dict):
        return payload
    out = copy.deepcopy(payload)
    access = EvidenceAccess(observer, contract_id=contract_id)
    any_redaction = False

    condition_evidence = payload.get("condition_evidence")
    if isinstance(condition_evidence, dict):
        redacted_condition = redact_condition_evidence(condition_evidence, access)
        out["condition_evidence"] = redacted_condition
        if isinstance(redacted_condition, dict) and redacted_condition.get("redacted"):
            any_redaction = True

    transfer_evidence = payload.get("transfer_evidence")
    if isinstance(transfer_evidence, dict):
        redacted_transfer = redact_transfer_evidence(transfer_evidence, access)
        out["transfer_evidence"] = redacted_transfer
        if isinstance(redacted_transfer, dict) and redacted_transfer.get("redacted"):
            any_redaction = True

    if any_redaction:
        out["permission"] = REDACTED
        out["redacted"] = True
    return out


__all__ = [
    "REDACTED",
    "EvidenceAccess",
    "contract_readable_by",
    "refs_in_expression",
    "comparison_refs",
    "redact_transfer_evidence",
    "redact_condition_block",
    "redact_condition_evidence",
    "redact_default_evidence",
    "redact_formula",
    "redact_rule_executed_payload",
]
