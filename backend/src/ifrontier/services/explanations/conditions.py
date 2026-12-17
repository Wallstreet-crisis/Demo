from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple
from .sources import (
    _ACTIVATED_EVENT,
    _COMPARE_OPS,
    _CREATED_EVENT,
    _DEFAULTED_EVENT,
    _FLIP_OP,
    _RULE_EVENT,
    _SETTLED_EVENT,
    _SIGNED_EVENT,
    _event_actor_id,
    _finite,
    _norm,
    _unit_for,
)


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
    contract_events_loader=None,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]], List[str]]:
    """Resolve the provable subset of condition reads.

    Cross-contract reads (``contract.status:<other>`` / ``contract.runs:<other>:<rule>``)
    need the events of *that* contract only.  Callers should pass
    ``contract_events_loader`` (the indexed ``WHERE contract_id = ?`` loader)
    so the legacy full ``events`` scan is not needed; when it is omitted the
    old ``all_events_loader`` path is kept for compatibility.
    """

    known: Dict[str, Any] = {}
    readings: List[Dict[str, Any]] = []
    unresolved: List[Dict[str, Any]] = []
    notes: List[str] = []
    all_events: Optional[List[Dict[str, Any]]] = None
    contract_events: Dict[str, List[Dict[str, Any]]] = {}

    def get_all() -> List[Dict[str, Any]]:
        nonlocal all_events
        if all_events is None:
            all_events = list(all_events_loader() or [])
        return all_events

    def events_for_contract(target_contract_id: Any) -> List[Dict[str, Any]]:
        """Events of one contract; identical set to filtering ``get_all()``."""

        cid = str(target_contract_id or "")
        if contract_events_loader is not None:
            if cid not in contract_events:
                contract_events[cid] = list(contract_events_loader(cid) or [])
            return contract_events[cid]
        return [
            event
            for event in get_all()
            if str(event.get("contract_id") or "") == cid
        ]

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
                value, basis = _contract_status_at(
                    cid, target_event.get("commit_order"), events_for_contract(cid)
                )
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
                    for event in events_for_contract(cid)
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
