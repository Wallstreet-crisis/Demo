from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple
from .sources import (
    _EPS,
    _RULE_EVENT,
    _finite,
    _fmt,
    _fmt_asset,
    _unit_for,
)
from .formula import (
    _actual_legs_summary,
)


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
        + (
            "run_rules 的成功路径不写 CONTRACT_SETTLED 事件。"
            if execution.get("kind") == "rule"
            else "手动结算由 CONTRACT_SETTLED 事件记录；同一 settlement_event_id 的多腿分录只汇总一次。"
        )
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
