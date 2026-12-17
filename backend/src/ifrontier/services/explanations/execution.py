from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence
from .sources import (
    SCHEMA_VERSION,
    _DEFAULTED_EVENT,
    _EPS,
    _RULE_EVENT,
    _SETTLED_EVENT,
    _event_actor_id,
    _event_summary,
    _finite,
    _iso,
    _ledger_entries_for_event,
    _load_contract_events,
    _load_all_events,
    _norm,
    _right_projection_at,
)
from .terms import (
    _build_terms_timeline,
    _rule_by_id,
    _select_terms_for_execution,
    _terms_without_memo,
)
from .evidence_binding import (
    _build_completion,
    _build_terms_binding,
)
from .conditions import (
    _analyze_condition,
    _resolve_condition_reads,
)
from .formula import (
    _actual_legs_summary,
    _compute_formula,
    _extract_transfer_specs,
    _ledger_legs,
)
from .rights import (
    _cycle_graphs,
    _right_transfer_views,
    _right_usage_view,
    _static_condition_value,
)
from .ledger import (
    _actual_block,
    _aggregate_changes,
    _event_order,
    _execution_summary,
    _is_visible,
    _match_actual_to_formula,
    _run_counts_for_target,
)
from .transfers import (
    _default_evidence_view,
    _formula_evidence_coverage,
    _formula_from_transfer_evidence,
    _reconcile_scaled_legs,
)
from .access import EvidenceAccess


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
    # Observer-scoped access: private readings/availability/shortfall are only
    # disclosed to the account owner/controller (see explanations.access).
    access = EvidenceAccess(observer, contract_id=contract_id, row=row, events=events)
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

    binding_result = _build_terms_binding(
        payload=payload,
        terms_selection=terms_selection,
        timeline=timeline,
        target_event=target_event,
        evidence_conflicts=evidence_conflicts,
    )
    terms_binding = binding_result["terms_binding"]
    terms_verified = binding_result["terms_verified"]
    terms_proven = binding_result["terms_proven"]
    effective_terms_status = binding_result["effective_terms_status"]
    selected_terms = binding_result["selected_terms"]
    binding_status = binding_result["binding_status"]
    binding_notes = binding_result["binding_notes"]
    completion, completion_unrecorded = _build_completion(
        payload=payload,
        is_rule=is_rule,
        executed=executed,
        settlement_id=settlement_id,
        run_index=run_index,
        runs_before=runs_before,
        runs_after=runs_after,
        defaulted_event=defaulted_event,
        fill_ratio=fill_ratio,
        row=row,
        events=events,
        target_event=target_event,
        terms_proven=terms_proven,
        selected_terms=selected_terms,
        evidence_conflicts=evidence_conflicts,
    )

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
                    contract_events_loader=_load_contract_events,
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
    # Withhold recorded values, comparison values/branch results and derived
    # bounds for references the observer cannot read.  The overall condition
    # result and the expression (contract terms) stay visible to parties.
    condition = access.redact_condition_block(condition)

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
    # Formula obligations derived from withheld reads/shortfalls are withheld
    # per group; literal/term-derived amounts and actual paid legs survive.
    formula = access.redact_formula(formula, transfer_evidence=transfer_evidence)
    formula_all_zero: Optional[bool] = None
    if formula.get("status") == "known":
        groups = formula.get("by_group") or []
        if all(_finite(group.get("quantity")) is not None for group in groups):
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
    required_allowed = {
        (
            _norm(group.get("from")),
            str(group.get("asset_type") or "").upper(),
            str(group.get("symbol") or ""),
        )
        for group in (formula.get("by_group") or [])
        if isinstance(group, dict) and group.get("quantity") is not None
    }
    default_evidence = access.redact_default_evidence(
        _default_evidence_view(
            transfer_evidence,
            fill_ratio=fill_ratio,
            defaulted_event=defaulted_event,
        ),
        transfer_evidence=transfer_evidence,
        required_allowed=required_allowed,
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
            short_groups = short.get("by_group") or []
            if any(item.get("quantity") is None for item in short_groups):
                short_abs = float("inf")
            else:
                short_abs = sum(
                    abs(_finite(item.get("quantity")) or 0.0) for item in short_groups
                )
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
    if executed and transfer_evidence is None:
        add_unknown(
            "transfer_evidence_not_recorded",
            "旧事件缺少 transfer_evidence；执行时的公式读值、缩放腿与可用量原因只能按账本、"
            "CONTRACT_DEFAULTED 与条款回退推断，无法核对执行记录。",
        )
    if completion_unrecorded:
        add_unknown(
            "completion_evidence_not_recorded",
            "旧事件未记录 runs_before/runs_after/completes_contract；执行期次与完成依据只能按事件顺序派生，"
            "不能当作已记录事实。",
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
    if not terms_verified:
        add_unknown(
            "terms_version_unverified",
            "无法证目标执行时的条款版本（缺少 digest、旧归档或摘要不一致）；"
            "条件表达式/阈值/静态金额分腿已降级，金额仅按执行路径/执行记录给出。",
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

    terms_ok = bool(terms_verified and selected_terms is not None)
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
    if executed and transfer_evidence is None:
        missing.append("transfer_evidence_not_recorded")
    if completion_unrecorded:
        missing.append("completion_evidence_not_recorded")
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
        or (executed and transfer_evidence is None)
        or completion_unrecorded
        or (default_case and not default_evidence.get("present"))
    )
    missing_reads = bool(condition_missing_refs) or bool(formula_missing)
    full_historical = bool(
        (not missing_reads)
        and terms_ok
        and row is not None
        and (not default_case or default_evidence.get("present"))
        and not evidence_conflicts
        and not completion_unrecorded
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
        + (
            [
                "条款版本由事件顺序派生（数据库没有原生版本号），并与执行事件记录的 "
                "terms_digest 核对一致（verified）；摘要只证明版本一致，不复制条款内容。"
            ]
            if terms_ok
            else []
        ),
    }
    if access.redacted:
        # Redaction is an observer-scope limitation, not fabricated evidence.
        # Entry counts and the contract outcome stay comparable across worlds
        # that differ only in withheld private facts.
        missing.append("insufficient_permission")
        coverage["complete"] = False
        coverage["full_historical_evidence"] = False
        coverage["degraded"] = True
        coverage["redacted"] = True
        coverage["missing"] = sorted(set(missing))
        coverage["notes"] = list(coverage["notes"]) + [
            "部分读值/可用量/缺口因观察者权限不足已脱敏（insufficient_permission）；"
            "未披露未授权原值，旧档无证据仍保持 unknown。"
        ]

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
        "note": (
            "合约状态与 runs 本身不证明款项已支付；实付以账本分录为准。"
            + (
                "run_rules 的成功路径不写 CONTRACT_SETTLED 事件。"
                if is_rule
                else "手动结算写入 CONTRACT_SETTLED（违约时同时写 CONTRACT_DEFAULTED）；"
                "同一 settlement_event_id 的多腿账本分录只汇总一次。"
            )
        ),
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

    terms_summary_selection = dict(terms_selection)
    terms_summary_selection["status"] = effective_terms_status
    summary = _execution_summary(
        target_event=target_event,
        execution=execution,
        actual=actual,
        formula=formula,
        settlement=settlement,
        rights=rights,
        target=target_block,
        terms_selection=terms_summary_selection,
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

    transfer_evidence_block = {
        "present": transfer_evidence is not None,
        "source": (
            f"contract.{str(target_event.get('logical_type') or '').split('.')[-1]}.transfer_evidence"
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
    }
    if transfer_evidence is not None:
        transfer_evidence_block = access.redact_transfer_evidence(
            transfer_evidence_block, required_allowed=required_allowed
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
            "status": effective_terms_status,
            "selection_status": terms_selection.get("status"),
            "verified": bool(terms_verified),
            "binding_status": binding_status,
            "version": terms_selection.get("version") if terms_proven else None,
            "source": terms_selection.get("source") if terms_proven else None,
            "rule": rule if terms_proven else None,
            "rule_found": rule_found if is_rule else None,
            "snapshot": _terms_without_memo(terms_selection.get("terms"))
            if terms_proven
            else None,
            "candidates": [
                {**candidate, "terms": _terms_without_memo(candidate.get("terms"))}
                for candidate in (terms_selection.get("candidates") or [])
            ],
            "notes": list(terms_selection.get("notes") or []) + list(binding_notes),
            "timeline_status": timeline.get("status"),
            "unlogged_change_detected": timeline.get("unlogged_change_detected"),
        },
        "terms_binding": terms_binding,
        "completion": completion,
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
        "transfer_evidence": transfer_evidence_block,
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
