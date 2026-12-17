from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple
from ifrontier.services.game_time import economic_now
from .sources import (
    _ACTIVATED_EVENT,
    _COMPARE_OPS,
    _RULE_EVENT,
    _finite,
    _iso,
    _norm,
    _parse_dt,
    _right_events_for_credential,
    _right_projection_at,
    _right_status_after_event,
    _unit_for,
)
from .conditions import (
    _static_compare,
    _static_value,
)
from .formula import (
    _extract_transfer_specs,
)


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
