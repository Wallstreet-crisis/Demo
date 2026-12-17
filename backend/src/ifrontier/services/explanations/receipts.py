from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple
from ifrontier.services.game_time import economic_now
from .sources import (
    SCHEMA_VERSION,
    _DEFAULTED_EVENT,
    _RULE_EVENT,
    _SETTLED_EVENT,
    _contract_authorised,
    _contract_context,
    _denial,
    _empty_rights,
    _event_summary,
    _iso,
    _parse_dt,
    _public_redaction,
)
from .ledger import (
    _event_order,
    _is_visible,
)
from .execution import (
    _build_execution,
)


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
