"""Clause-version binding and execution-period / completion checks.

Extracted from ``explanations.execution`` so the per-receipt explanation
function stays focused on assembling the receipt.  Both helpers are pure,
read-only functions: they never read current balances or write state.

* ``_build_terms_binding`` compares the execution event's ``terms_digest``
  with the canonical digest of the clause snapshot selected from the event
  timeline and classifies the result as ``verified`` / ``unverified`` /
  ``mismatch`` (设计 14 §2, 设计 15 §四.1).
* ``_build_completion`` checks the recorded ``runs_before`` / ``runs_after``
  and ``completes_contract`` marker against values derived from the executed
  rule receipts and the selected clause snapshot, and explains the single
  settlement identity (manual settlements have no rule runs).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from .ledger import _event_order
from .sources import _EPS, _RULE_EVENT
from .terms import _terms_digest, _terms_rules_count


def _build_terms_binding(
    *,
    payload: Dict[str, Any],
    terms_selection: Dict[str, Any],
    timeline: Dict[str, Any],
    target_event: Dict[str, Any],
    evidence_conflicts: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Return binding diagnostics plus the effective clause-version decision."""

    # Clause-version binding (执行证据与条款版本关联).  The execution event
    # records a stable SHA-256 of the execution-time terms; the explanation
    # recomputes the digest of the snapshot selected by the event timeline and
    # only marks that snapshot verified on an exact match.  Old events without
    # a digest stay explicitly unverified; a mismatch (tampered event digest or
    # a contract row rewritten after execution) is a conflict and the selected
    # clause must not be asserted as proven fact.
    raw_digest = payload.get("terms_digest")
    recorded_digest = (
        str(raw_digest).strip().lower()
        if isinstance(raw_digest, str) and raw_digest.strip()
        else None
    )
    raw_rules_count = payload.get("terms_rules_count")
    recorded_rules_count = (
        int(raw_rules_count)
        if isinstance(raw_rules_count, int) and not isinstance(raw_rules_count, bool)
        else None
    )
    selected_terms = (
        terms_selection.get("terms")
        if terms_selection.get("status") == "proven"
        and isinstance(terms_selection.get("terms"), dict)
        else None
    )
    selected_digest = _terms_digest(selected_terms) if selected_terms is not None else None
    selected_rules_count = (
        _terms_rules_count(selected_terms) if selected_terms is not None else None
    )
    timeline_current_terms = (
        timeline.get("current_terms")
        if isinstance(timeline.get("current_terms"), dict)
        else None
    )
    current_digest = _terms_digest(timeline_current_terms)
    current_rules_count = (
        _terms_rules_count(timeline_current_terms)
        if timeline_current_terms is not None
        else None
    )
    target_order = target_event.get("commit_order")
    snapshots_before = [
        snapshot
        for snapshot in (timeline.get("snapshots") or [])
        if snapshot.get("effective_order") is not None
        and target_order is not None
        and int(snapshot["effective_order"]) < int(target_order)
    ]
    last_snapshot_before = snapshots_before[-1] if snapshots_before else None
    last_snapshot_before_digest = (
        _terms_digest(last_snapshot_before.get("terms"))
        if isinstance(last_snapshot_before, dict)
        else None
    )
    digest_conflict = False
    rules_count_conflict = False
    binding_notes: List[str] = []
    if recorded_digest is None:
        binding_status = "unverified_no_digest"
        binding_notes.append(
            "事件未记录 terms_digest（旧事件或旧归档）；条款版本明确未验证，"
            "不能把时间线候选快照当作执行时已证条款。"
        )
    elif selected_terms is not None:
        if recorded_digest == selected_digest:
            if (
                recorded_rules_count is not None
                and selected_rules_count is not None
                and recorded_rules_count != selected_rules_count
            ):
                binding_status = "mismatch"
                rules_count_conflict = True
                binding_notes.append(
                    "事件 terms_rules_count 与时间线选中条款快照的规则数不一致。"
                )
            else:
                binding_status = "verified"
                binding_notes.append("事件 terms_digest 与按事件顺序选中的条款快照摘要一致。")
        else:
            binding_status = "mismatch"
            digest_conflict = True
            binding_notes.append("事件 terms_digest 与时间线选中的条款快照摘要不一致。")
    elif timeline.get("status") == "unlogged_change":
        if current_digest is not None and recorded_digest == current_digest:
            binding_status = "unlogged_change_current_row_matches"
            binding_notes.append(
                "存在未留事件的条款修改；当前条款行与事件 digest 一致，"
                "但修改生效时间不可证明，不能标为 verified。"
            )
        else:
            binding_status = "mismatch"
            digest_conflict = True
            binding_notes.append(
                "存在未留事件的条款修改，且当前条款行与执行事件 terms_digest 不一致："
                "条款可能在该次执行后被改写，不能把当前条款当作执行时条款。"
            )
    elif current_digest is None:
        binding_status = "unverified_row_missing"
        binding_notes.append(
            "合约行缺失且时间线无法证明执行时条款快照；事件 digest 无法与当前条款核对。"
        )
    elif recorded_digest == current_digest:
        binding_status = "unverified_no_snapshot"
        binding_notes.append(
            "时间线无法证明执行时条款快照；当前条款行与事件 digest 一致，"
            "但缺少可证明的历史版本（未标 verified）。"
        )
    else:
        binding_status = "mismatch"
        digest_conflict = True
        binding_notes.append(
            "事件 terms_digest 与当前条款行不一致，且时间线无法证明执行时条款快照。"
        )

    terms_verified = binding_status == "verified"
    terms_proven = bool(terms_verified and selected_terms is not None)
    if terms_verified:
        effective_terms_status = "proven"
    elif binding_status == "mismatch":
        effective_terms_status = "conflict"
    elif binding_status == "unverified_no_digest":
        effective_terms_status = "unverified_no_digest"
    else:
        effective_terms_status = terms_selection.get("status")
    terms_binding_conflicts: List[Dict[str, Any]] = []
    if digest_conflict:
        terms_binding_conflicts.append(
            {
                "code": "terms_digest_mismatch",
                "recorded_digest": recorded_digest,
                "selected_snapshot_digest": selected_digest,
                "current_row_digest": current_digest,
                "timeline_status": timeline.get("status"),
                "binding_status": binding_status,
                "note": (
                    "事件记录的条款摘要与执行时条款快照/当前条款行不一致；"
                    "不能把所选条款当作已证事实，条件表达式与静态金额已降级。"
                ),
            }
        )
        evidence_conflicts.append(terms_binding_conflicts[-1])
    if rules_count_conflict:
        terms_binding_conflicts.append(
            {
                "code": "terms_rules_count_conflict",
                "recorded_rules_count": recorded_rules_count,
                "selected_snapshot_rules_count": selected_rules_count,
                "note": "事件记录的规则数与时间线选中条款快照不一致。",
            }
        )
        evidence_conflicts.append(terms_binding_conflicts[-1])
    terms_binding = {
        "status": binding_status,
        "verified": bool(terms_verified),
        "digest_algorithm": "sha256",
        "canonicalization": "json.dumps(terms, sort_keys=True, ensure_ascii=False, separators=(',', ':'))",
        "recorded_rules_count": recorded_rules_count,
        "selected_snapshot": {
            "selection_status": terms_selection.get("status"),
            "version": terms_selection.get("version"),
            "rules_count": selected_rules_count,
        },
        "current_row": {
            "timeline_status": timeline.get("status"),
            "unlogged_change_detected": bool(timeline.get("unlogged_change_detected")),
            "rules_count": current_rules_count,
            "matches_recorded": bool(
                recorded_digest is not None and current_digest == recorded_digest
            ),
        },
        "last_logged_snapshot_before_target": {
            "version": last_snapshot_before.get("version")
            if isinstance(last_snapshot_before, dict)
            else None,
            "matches_recorded": bool(
                recorded_digest is not None
                and last_snapshot_before_digest == recorded_digest
            ),
        },
        "conflicts": terms_binding_conflicts,
        "notes": binding_notes,
        "note": (
            "terms_digest 是对执行时 contract.terms_json 规范化的稳定 SHA-256，只记录摘要、不复制条款；"
            "旧事件没有 digest 时保持未验证，冲突时降级为 conflict/unknown。"
            "已验证时只展示核对结论与匹配标记；原始摘要保留在执行事件 payload，"
            "仅在未验证/冲突时随诊断一并列出。"
        ),
    }
    if not terms_verified:
        terms_binding["digests"] = {
            "recorded": recorded_digest,
            "selected_snapshot": selected_digest,
            "current_row": current_digest,
            "last_logged_snapshot_before_target": last_snapshot_before_digest,
        }

    return {
        "terms_binding": terms_binding,
        "terms_verified": terms_verified,
        "terms_proven": terms_proven,
        "effective_terms_status": effective_terms_status,
        "selected_terms": selected_terms,
        "binding_status": binding_status,
        "binding_notes": binding_notes,
    }


def _build_completion(
    *,
    payload: Dict[str, Any],
    is_rule: bool,
    executed: bool,
    settlement_id: Optional[str],
    run_index: Optional[int],
    runs_before: Optional[int],
    runs_after: Optional[int],
    defaulted_event: Optional[Dict[str, Any]],
    fill_ratio: Optional[float],
    row: Any,
    events: Sequence[Dict[str, Any]],
    target_event: Dict[str, Any],
    terms_proven: bool,
    selected_terms: Optional[Dict[str, Any]],
    evidence_conflicts: List[Dict[str, Any]],
) -> tuple[Dict[str, Any], bool]:
    """Return the completion block and whether the event lacks recorded fields."""

    # Execution period / completion basis (期次与完成依据).  Recorded
    # runs_before/runs_after and completes_contract are checked against values
    # derived from the event timeline and the selected clause snapshot.  Manual
    # settlements have no rule runs; their single settlement identity is the
    # event's own settlement_event_id.
    def _recorded_int(value: Any) -> Optional[int]:
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return value

    recorded_runs_before = _recorded_int(payload.get("runs_before"))
    recorded_runs_after = _recorded_int(payload.get("runs_after"))
    raw_completes = payload.get("completes_contract")
    recorded_completes = raw_completes if isinstance(raw_completes, bool) else None
    target_defaulted = bool(
        defaulted_event is not None
        or (fill_ratio is not None and fill_ratio < 1.0 - _EPS)
    )
    completion_basis: str
    completes_derived: Optional[bool] = None
    all_rules_exhausted_after: Optional[bool] = None
    if not is_rule:
        if fill_ratio is not None:
            completes_derived = bool(fill_ratio >= 1.0 - _EPS)
            completion_basis = "manual_top_level_settlement_fill_ratio"
        elif row is not None:
            completes_derived = (
                str(getattr(row, "status", "") or "").upper() == "SETTLED"
            )
            completion_basis = "manual_settlement_current_contract_status"
        else:
            completion_basis = "manual_settlement_completion_unproven"
    elif not executed:
        completion_basis = "target_not_executed"
    elif target_defaulted:
        completes_derived = False
        completion_basis = "target_execution_defaulted"
    elif not terms_proven:
        completion_basis = "terms_version_unverified"
    else:
        derived_rules = (
            selected_terms.get("rules") if isinstance(selected_terms, dict) else None
        )
        if not isinstance(derived_rules, list):
            completion_basis = "rules_not_proven"
        else:
            derived_counts: Dict[str, int] = {}
            for event in events:
                if event.get("logical_type") != _RULE_EVENT:
                    continue
                if _event_order(event) > _event_order(target_event):
                    continue
                if (event.get("payload") or {}).get("executed") is True:
                    rid = str((event.get("payload") or {}).get("rule_id") or "")
                    derived_counts[rid] = derived_counts.get(rid, 0) + 1
            exhausted = True
            applicable = False
            for rule_def in derived_rules:
                if not isinstance(rule_def, dict):
                    continue
                applicable = True
                rid = str(rule_def.get("rule_id") or "")
                schedule = rule_def.get("schedule") or {"type": "once"}
                if not rid or not isinstance(schedule, dict):
                    exhausted = False
                    break
                runs_now = derived_counts.get(rid, 0)
                stype = str(schedule.get("type") or "once")
                if stype == "once":
                    if runs_now < 1:
                        exhausted = False
                        break
                elif stype == "interval":
                    max_runs = schedule.get("max_runs")
                    if max_runs is None or runs_now < int(max_runs):
                        exhausted = False
                        break
                else:
                    exhausted = False
                    break
            if not applicable:
                completion_basis = "rules_not_proven"
            else:
                all_rules_exhausted_after = bool(exhausted)
                completes_derived = bool(exhausted)
                completion_basis = (
                    "all_rules_exhausted_after_target"
                    if exhausted
                    else "rules_remaining_after_target"
                )

    run_conflicts: List[Dict[str, Any]] = []
    if is_rule:
        if (
            recorded_runs_before is not None
            and runs_before is not None
            and recorded_runs_before != runs_before
        ):
            run_conflicts.append(
                {
                    "code": "runs_count_conflict",
                    "field": "runs_before",
                    "recorded": recorded_runs_before,
                    "derived": runs_before,
                    "note": "事件记录的 runs_before 与按规则回执顺序派生的执行次数不一致。",
                }
            )
        if (
            recorded_runs_after is not None
            and runs_after is not None
            and recorded_runs_after != runs_after
        ):
            run_conflicts.append(
                {
                    "code": "runs_count_conflict",
                    "field": "runs_after",
                    "recorded": recorded_runs_after,
                    "derived": runs_after,
                    "note": "事件记录的 runs_after 与按规则回执顺序派生的执行次数不一致。",
                }
            )
    completion_conflict = bool(
        executed
        and recorded_completes is not None
        and completes_derived is not None
        and recorded_completes != completes_derived
    )
    for item in run_conflicts:
        evidence_conflicts.append(item)
    if completion_conflict:
        evidence_conflicts.append(
            {
                "code": "completion_marker_conflict",
                "recorded_completes_contract": recorded_completes,
                "derived_completes_contract": completes_derived,
                "basis": completion_basis,
                "note": "事件记录的完成标记与按事件顺序/条款派生的完成依据不一致。",
            }
        )
    if run_conflicts or completion_conflict:
        completion_status = "conflict"
    elif not executed:
        completion_status = "not_applicable"
    elif recorded_completes is None or completes_derived is None:
        completion_status = "unverified"
    else:
        completion_status = "verified"
    if is_rule:
        if recorded_runs_before is None and recorded_runs_after is None:
            runs_status = "unverified"
        elif run_conflicts:
            runs_status = "conflict"
        else:
            runs_status = "verified"
    else:
        runs_status = "not_applicable_no_rule_runs"
    completion_unrecorded = bool(
        executed
        and (
            recorded_completes is None
            or (
                is_rule
                and (recorded_runs_before is None or recorded_runs_after is None)
            )
        )
    )
    completion_conflicts = list(run_conflicts)
    if completion_conflict:
        completion_conflicts.append(
            {
                "code": "completion_marker_conflict",
                "recorded_completes_contract": recorded_completes,
                "derived_completes_contract": completes_derived,
                "basis": completion_basis,
            }
        )
    completion = {
        "kind": "manual_settlement" if not is_rule else "rule_execution",
        "status": completion_status,
        "settlement_identity": {
            "settlement_event_id": settlement_id,
            "single_identity_per_receipt": True,
            "rule_runs": bool(is_rule),
            "aggregation": (
                "ledger entries for this settlement_event_id are paired into legs and summed once; "
                "retries reuse the identity and are never re-summed"
            ),
            "note": (
                "手动 settle 没有规则 runs，唯一结算身份即本事件的 settlement_event_id。"
                if not is_rule
                else "规则执行以期次 (rule_id, run_index) 与 settlement_event_id 定位；重试/下一期为独立回执。"
            ),
        },
        "runs": {
            "recorded": {
                "runs_before": recorded_runs_before,
                "runs_after": recorded_runs_after,
            },
            "derived": {
                "runs_before": runs_before if is_rule else None,
                "runs_after": runs_after if is_rule else None,
                "run_index": run_index if is_rule else None,
            },
            "status": runs_status,
            "consistent": (
                None
                if runs_status in {"unverified", "not_applicable_no_rule_runs"}
                else runs_status != "conflict"
            ),
            "note": (
                "手动 settle 无规则 runs（runs_before/runs_after 为 None）。"
                if not is_rule
                else "runs 由规则回执顺序派生，并与事件记录的 runs_before/runs_after 核对。"
            ),
        },
        "completes_contract": {
            "recorded": recorded_completes,
            "derived": completes_derived,
            "all_rules_exhausted_after": all_rules_exhausted_after,
            "basis": completion_basis,
            "consistent": (
                None
                if recorded_completes is None or completes_derived is None
                else not completion_conflict
            ),
            "note": (
                "仅当本次规则执行后所有规则已耗尽且未违约时才为 true；"
                "defaulted/未耗尽为 false/None。手动结算以顶层划转是否全额完成并置 SETTLED 为据。"
            ),
        },
        "conflicts": completion_conflicts,
        "notes": [
            "同一 settlement_event_id 下的多腿账本分录只配对/汇总一次；重试与合法下一期使用不同回执身份。",
            "旧事件缺少 runs_before/runs_after/completes_contract 时，期次与完成依据保持 unverified，"
            "仅展示按事件顺序派生的参考值。",
        ],
        "note": "完成依据与期次核对；状态/runs 本身不证明款项已支付，实付仍以账本分录为准。",
    }

    return completion, completion_unrecorded
