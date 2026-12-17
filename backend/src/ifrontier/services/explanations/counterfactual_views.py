"""Output views for bounded contract-choice counterfactuals (设计 14 §4.4).

Pure output layer for :mod:`ifrontier.services.explanations.counterfactual`:
stable (simulation-local) ID tokens, explanation redaction wrapping,
formal/hypothetical/comparison/unknowns/coverage views and summaries.  This
module never takes snapshots, opens connections, runs the contract engine or
decides authorization; the core imports it and it must not import
``counterfactual`` (no import cycles).
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from ifrontier.services.contract_rules import should_run

from .receipts import explain_contract_execution
from .sources import SCHEMA_VERSION, _event_actor_id, _fmt, _iso, _parse_dt

EXPLANATION_NAME = "contract_rule_choice_counterfactual"
DEFAULT_MAX_SNAPSHOT_BYTES = 64 * 1024 * 1024
MAX_SNAPSHOT_ENV = "IF_COUNTERFACTUAL_MAX_SNAPSHOT_BYTES"

# 只存在于隔离快照/墙钟里的标识与时间字段，不进入稳定的试算输出。
_VOLATILE_KEYS = {
    "commit_order",
    "ledger_order",
    "from_ledger_order",
    "to_ledger_order",
    "recorded_at",
    "ledger_recorded_at_min",
    "from_entry_id",
    "to_entry_id",
}


def _counterfactual_markers() -> Dict[str, Any]:
    return {
        "kind": "counterfactual",
        "is_hypothetical": True,
        "writes_formal_state": False,
        "side_effects": {"formal_ledger": False, "formal_events": False, "formal_contracts": False, "formal_rights": False, "formal_accounts": False, "formal_clock": False, "official_messages": False, "model_calls": False, "automatic_execution": False},
    }

def _request_block(
    *,
    contract_id: Optional[str],
    action: str,
    rule_id: Optional[str],
    actor_id: Any,
    observer: Any,
    as_of_requested: Optional[datetime],
) -> Dict[str, Any]:
    block: Dict[str, Any] = {
        "action": action,
        "rule_id": rule_id,
        "actor_id": None if actor_id is None else str(actor_id),
        "observer": None if observer is None else str(observer),
        "as_of_requested": _iso(as_of_requested) if as_of_requested is not None else None,
    }
    if contract_id:
        block["contract_id"] = contract_id
    return block

def _unknowns_intro() -> List[Dict[str, Any]]:
    return [
        {"code": "counterfactual_not_formal_fact", "message": "试算世界中的执行、分录、权利变化和合约状态都是假设结果，不是正式已发生事实；不得写入正式账本、事件、消息或历史叙述。"},
        {"code": "counterfactual_single_action_only", "message": "只模拟当前快照上的一次明确动作；不支持多步连锁、NPC 反应、后续消息/新闻、自动执行或随机序列推进。"},
        {"code": "independent_debt_not_modeled", "message": "系统没有独立债务、原债余额或冲抵登记；公式缺口/预计违约不等于可追索债务。"},
        {"code": "occupation_and_recourse_not_modeled", "message": "系统没有冻结、预留、占用或追索模型；预计分录不代表资金已被占用、可提款或可被追索。"},
        {"code": "future_not_guaranteed", "message": "试算不承诺未来：正式执行时的时钟、并发写入、条款或状态可能已变化；重复试算只在相同快照与同一经济时刻下稳定。"},
    ]

def _append_unknowns(
    target: List[Dict[str, Any]], source: Iterable[Any], *, skip: Iterable[str] = ()
) -> None:
    seen = {str(item.get("code")) for item in target if isinstance(item, dict)}
    skipped = {str(code) for code in skip}
    for item in source or []:
        if not isinstance(item, dict):
            continue
        code = str(item.get("code") or "")
        if not code or code in seen or code in skipped:
            continue
        seen.add(code)
        target.append({"code": code, "message": str(item.get("message") or "")})

def _supported_scope() -> List[str]:
    return [
        "observer 可读的当前 ACTIVE 合约",
        "一次 run_rules（引擎按当前条款顺序执行所有到期规则；rule_id 仅选择主结果，不会隔离其它规则）",
        "一次手动 settle（顶层 transfers）",
        "引擎当前支持的 once / interval 调度、条件、CASH / EQUITY / RIGHT 腿与默认/部分补足策略",
        "房间当前经济时刻（暂停/固定时钟可用 as_of 精确对齐；运行中时钟只接受当前时刻附近并记录实际执行时刻）",
        "观察者视角的既有 EvidenceAccess 脱敏（原值/可用量/缺口/原因）",
    ]

def _not_supported_scope() -> List[str]:
    return [
        "多步连锁、跨合约后续推演、NPC/玩家反应、后续消息或新闻、自动执行",
        "任意过去或未来时点的状态回放（快照始终是当前已提交状态）",
        "修改条款、签署、激活、撤销、终止或其它动作（只模拟一次 run_rules / settle）",
        "多规则合约中只运行指定规则（真实 run_rules 会执行全部到期规则）",
        "冻结/预留/占用、独立债务、追索、冲抵或担保登记（仍为 unknown）",
        "承诺未来真实执行结果；正式执行可能因并发、时钟推进或状态变化而不同",
    ]

def _rule_runs(rule_state: Any) -> Dict[str, int]:
    out: Dict[str, int] = {}
    if isinstance(rule_state, dict):
        for rule_id, state in rule_state.items():
            if isinstance(state, dict):
                try:
                    out[str(rule_id)] = int(state.get("runs") or 0)
                except (TypeError, ValueError):
                    out[str(rule_id)] = 0
    return out

def _new_entity_tokens(new_events: Sequence[Dict[str, Any]], conn: Any) -> Dict[str, str]:
    """Build deterministic tokens for simulation-local IDs (never raw UUIDs)."""

    tokens: Dict[str, str] = {}
    counters = {"event": 0, "settlement": 0, "ledger": 0, "right": 0}

    def _assign(prefix: str, kind: str, value: Any) -> None:
        text = str(value or "")
        if not text or text in tokens:
            return
        counters[kind] += 1
        tokens[text] = f"hyp-{prefix}-{counters[kind]}"

    settlement_ids: List[str] = []
    for event in new_events:
        event_id = event.get("event_id")
        _assign("event", "event", event_id)
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        sid = payload.get("settlement_event_id")
        if sid:
            _assign("settlement", "settlement", sid)
            if str(sid) not in settlement_ids:
                settlement_ids.append(str(sid))

    for sid in settlement_ids:
        try:
            rows = conn.execute(
                "SELECT entry_id FROM ledger_entries WHERE event_id = ? ORDER BY rowid ASC",
                (sid,),
            ).fetchall()
        except sqlite3.Error:
            rows = []
        for row in rows:
            _assign("ledger-entry", "ledger", row["entry_id"])
        try:
            rows = conn.execute(
                "SELECT event_id FROM right_events WHERE event_id LIKE ? ORDER BY rowid ASC",
                (sid + ":%",),
            ).fetchall()
        except sqlite3.Error:
            rows = []
        for row in rows:
            _assign("right-event", "right", row["event_id"])
    return tokens

def _normalise_simulation(value: Any, tokens: Dict[str, str]) -> Any:
    """Deep-copy an explanation, dropping wall-clock/rowid noise and mapping sim IDs."""

    if isinstance(value, dict):
        out: Dict[str, Any] = {}
        for key, item in value.items():
            if key in _VOLATILE_KEYS:
                continue
            out[key] = _normalise_simulation(item, tokens)
        return out
    if isinstance(value, list):
        return [_normalise_simulation(item, tokens) for item in value]
    if isinstance(value, tuple):
        return [_normalise_simulation(item, tokens) for item in value]
    if isinstance(value, str):
        return tokens.get(value, value)
    return value

def _annotate_hypothetical_explanation(explanation: Dict[str, Any]) -> Dict[str, Any]:
    """Make it impossible to mistake a reused explanation for formal history."""

    explanation["explanation"] = EXPLANATION_NAME
    explanation["counterfactual_context"] = {
        "is_hypothetical": True,
        "not_formal_fact": True,
        "formal_state_unchanged": True,
        "source": "isolated temporary room snapshot (same engine, same rules)",
        "note": "本解释来自隔离试算库中的假设执行，不是正式已发生事实；settlement.contract_status_current 仅指试算世界中的状态，正式状态见 formal。",
    }
    summary = str(explanation.get("summary") or "")
    explanation["summary"] = "【试算世界·假设，不是正式事实】" + summary
    settlement = explanation.get("settlement")
    if isinstance(settlement, dict):
        settlement["status_source"] = (
            "isolated simulation snapshot after the hypothetical action (not formal state)"
        )
    return explanation

def _outcome_from_explanation(
    *,
    kind: str,
    rule_id: Optional[str],
    explanation: Dict[str, Any],
    event_ref: Optional[str],
) -> Dict[str, Any]:
    exe = explanation.get("execution") or {}
    terms = explanation.get("terms") or {}
    executed_raw = exe.get("executed_at") or explanation.get("as_of")
    executed_dt = _parse_dt(executed_raw) if executed_raw else None
    executed_at = _iso(executed_dt) if executed_dt is not None else executed_raw
    return {
        "kind": kind,
        "rule_id": rule_id,
        "is_hypothetical": True,
        "receipt_written": True,
        "event_ref": event_ref,
        "evaluated": exe.get("evaluated"),
        "executed": exe.get("executed"),
        "reason": exe.get("reason"),
        "execution_state": exe.get("execution_state"),
        "run_index": exe.get("run_index"),
        "attempt_index": exe.get("attempt_index"),
        "runs_before": exe.get("runs_before"),
        "runs_after": exe.get("runs_after"),
        "executed_at": executed_at,
        "terms": {
            "status": terms.get("status"),
            "version": terms.get("version"),
            "source": terms.get("source"),
        },
        "explanation": explanation,
    }

def _synthetic_outcome(
    *,
    kind: str,
    rule_id: Optional[str],
    execution_state: str,
    reason: str,
    executed: bool,
    evaluated: Optional[bool],
    runs_before: Optional[int],
    executed_at: Optional[str],
    terms: Optional[Dict[str, Any]],
    note: str,
) -> Dict[str, Any]:
    return {
        "kind": kind,
        "rule_id": rule_id,
        "is_hypothetical": True,
        "receipt_written": False,
        "event_ref": None,
        "evaluated": evaluated,
        "executed": executed,
        "reason": reason,
        "execution_state": execution_state,
        "run_index": None,
        "attempt_index": None,
        "runs_before": runs_before,
        "runs_after": runs_before,
        "executed_at": executed_at,
        "terms": {
            "status": (terms or {}).get("status"),
            "version": (terms or {}).get("version"),
            "source": (terms or {}).get("source"),
        },
        "explanation": None,
        "note": note,
    }

def _event_time_iso(event: Dict[str, Any], fallback: datetime) -> str:
    payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
    for key in ("executed_at", "settled_at", "defaulted_at", "activated_at"):
        if payload.get(key):
            dt = _parse_dt(payload.get(key))
            if dt is not None:
                return _iso(dt)  # type: ignore[return-value]
    dt = _parse_dt(event.get("occurred_at"))
    if dt is not None:
        return _iso(dt)  # type: ignore[return-value]
    return _iso(fallback)  # type: ignore[return-value]

def _synthetic_due(
    *,
    row: Any,
    rule: Dict[str, Any],
    before_rule_state: Dict[str, Any],
    now_dt: datetime,
) -> Optional[bool]:
    schedule = rule.get("schedule") or {"type": "once"}
    if not isinstance(schedule, dict):
        return None
    activated_at = getattr(row, "activated_at", None) or getattr(
        row, "status_changed_at", None
    ) or getattr(row, "created_at", None)
    try:
        return bool(
            should_run(
                schedule,
                before_rule_state if isinstance(before_rule_state, dict) else {},
                now=now_dt,
                activated_at=activated_at,
            )
        )
    except ValueError:
        return None

def _termination_note(
    *,
    action: str,
    primary: Optional[Dict[str, Any]],
) -> str:
    if primary is None:
        return "本次动作未产生新的规则/结算回执。"
    state = str(primary.get("execution_state") or "")
    if state == "executed_paid":
        return "试算世界预计执行并足额划转。"
    if state == "executed_defaulted_partial":
        return "试算世界预计执行但未足额支付，并按默认策略记为违约。"
    if state == "executed_defaulted_zero_paid":
        return "试算世界预计执行但未发生任何划转，并记为违约。"
    if state == "executed_zero_paid":
        return "试算世界预计执行但按约无需支付。"
    if state == "condition_false":
        return "试算世界预计条件不成立，规则未执行。"
    if state == "schedule_blocked":
        return "试算世界预计规则尚未到期或调度不允许，未执行。"
    if state == "not_reached":
        return "试算世界预计因前一规则违约而未到达该规则。"
    if state in {"not_executed", "not_attempted"}:
        return "试算世界预计未执行。"
    if action == "settle":
        return "试算世界预计完成一次手动结算。"
    return "试算结果见 outcomes 与各自解释。"

def _formal_block(*, cid: str, row: Any, formal_exp: Dict[str, Any], now_dt: datetime) -> Dict[str, Any]:
    """Formal (already-committed) facts captured before the trial action."""

    return {
        "is_formal_fact": True, "is_hypothetical": False, "captured_at": _iso(now_dt),
        "contract_id": cid, "contract_status": str(row.status or ""),
        "rule_state": row.rule_state if isinstance(row.rule_state, dict) else {}, "rule_runs": _rule_runs(row.rule_state),
        "source": "committed room database snapshot (read-only copy) at captured_at; this call did not modify it",
        "explanation": formal_exp,
    }


def _build_ok_result(
    *,
    cid: str,
    observer: Any,
    actor_value: str,
    actor_is_system: bool,
    selected_rule: Optional[str],
    action: str,
    as_of_dt: Optional[datetime],
    now_dt: datetime,
    after_now_dt: datetime,
    time_block: Dict[str, Any],
    snapshot_meta: Dict[str, Any],
    formal_block: Dict[str, Any],
    formal_exp: Dict[str, Any],
    before_row: Any,
    after_row: Any,
    new_events: Sequence[Dict[str, Any]],
    dict_rules: Sequence[Dict[str, Any]],
    conn: Any,
) -> Dict[str, Any]:
    """Assemble the complete ``status="ok"`` envelope from the snapshot records.

    ``outcomes`` are the newly committed receipts in the isolated snapshot; the
    explanations are wrapped/normalised here and stay strictly under
    ``hypothetical``.  No formal write or extra engine call happens here.
    """

    tokens = _new_entity_tokens(new_events, conn)
    selected_time_ctx = dict(time_block)
    if new_events:
        selected_time_ctx["executed_at"] = _event_time_iso(new_events[0], after_now_dt)
    else:
        selected_time_ctx["executed_at"] = _iso(after_now_dt)
    selected_time_ctx["simulated_by"] = "real ContractService on isolated snapshot"

    terms_version_info = {
        "status": (formal_exp.get("terms") or {}).get("selected", {}).get("status")
        if isinstance(formal_exp.get("terms"), dict)
        else None,
        "version": (formal_exp.get("terms") or {}).get("selected", {}).get("version")
        if isinstance(formal_exp.get("terms"), dict)
        else None,
        "source": "formal.explanation.terms.selected (current terms snapshot)",
    }

    outcomes: List[Dict[str, Any]] = []
    defaulted_sids = {
        str((event.get("payload") or {}).get("settlement_event_id") or "")
        for event in new_events
        if event.get("logical_type") == "contract.defaulted"
    }
    defaulted_sids.discard("")

    if action == "run_rules":
        rule_events: Dict[str, List[Dict[str, Any]]] = {}
        for event in new_events:
            if event.get("logical_type") != "contract.rule_executed":
                continue
            payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
            rid = str(payload.get("rule_id") or "")
            if rid:
                rule_events.setdefault(rid, []).append(event)

        defaulted_seen = False
        for rule in dict_rules:
            rid = str(rule.get("rule_id") or "")
            pending_events = rule_events.get(rid) or []
            event = pending_events.pop(0) if pending_events else None
            before_state = (
                (before_row.rule_state or {}).get(rid) if isinstance(before_row.rule_state, dict) else None
            )
            runs_before = int(before_state.get("runs") or 0) if isinstance(before_state, dict) else 0
            if event is not None:
                event_time = _event_time_iso(event, after_now_dt)
                explanation = explain_contract_execution(
                    cid,
                    observer=observer,
                    execution_event_id=str(event.get("event_id")),
                    as_of=event_time,
                )
                if isinstance(explanation, dict) and explanation.get("status") == "ok":
                    normalised = _annotate_hypothetical_explanation(
                        _normalise_simulation(explanation, tokens)
                    )
                    outcome = _outcome_from_explanation(
                        kind="rule",
                        rule_id=rid,
                        explanation=normalised,
                        event_ref=tokens.get(str(event.get("event_id"))),
                    )
                else:
                    payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
                    outcome = _synthetic_outcome(
                        kind="rule",
                        rule_id=rid,
                        execution_state="receipt_without_explanation",
                        reason=str((explanation or {}).get("status") or "explanation_unavailable"),
                        executed=bool(payload.get("executed")),
                        evaluated=payload.get("evaluated"),
                        runs_before=runs_before,
                        executed_at=event_time,
                        terms=terms_version_info,
                        note="试算回执已产生，但同快照解释未能生成；不据此补写任何金额。",
                    )
                outcomes.append(outcome)
                # A default stops the run_rules loop; mark later rules not reached.
                event_sid = str((event.get("payload") or {}).get("settlement_event_id") or "")
                if event_sid and event_sid in defaulted_sids:
                    defaulted_seen = True
                continue

            if defaulted_seen:
                # Unreached because an earlier rule defaulted and the engine broke.
                state = "not_reached"
                reason = "earlier rule caused default; run_rules loop stopped"
                note = "引擎在前一规则违约后停止，未到达该规则；没有逐笔回执。"
                executed = False
                evaluated: Optional[bool] = None
            else:
                due = _synthetic_due(
                    row=before_row,
                    rule=rule,
                    before_rule_state=before_state if isinstance(before_state, dict) else {},
                    now_dt=after_now_dt,
                )
                if due is False:
                    state = "schedule_blocked"
                    reason = "schedule blocked (not due at simulation time)"
                    note = "试算时刻规则未到期/调度不允许；系统调度跳过不写逐笔回执。"
                    executed = False
                    evaluated = False
                elif due is True and actor_is_system:
                    state = "condition_false"
                    reason = "condition false (scheduler writes no per-tick receipt)"
                    note = "调度身份触发且已到期，但没有产生执行事件；引擎在条件不成立时不写逐笔事件。"
                    executed = False
                    evaluated = True
                else:
                    state = "no_new_receipt"
                    reason = "no new receipt (not due or not reached)"
                    note = "本次试算没有为该规则产生新的逐笔回执；可能未到期或未到达。"
                    executed = False
                    evaluated = None
            outcomes.append(
                _synthetic_outcome(
                    kind="rule",
                    rule_id=rid,
                    execution_state=state,
                    reason=reason,
                    executed=executed,
                    evaluated=evaluated,
                    runs_before=runs_before,
                    executed_at=_iso(after_now_dt),
                    terms=terms_version_info,
                    note=note,
                )
            )
    else:
        settled_event = next(
            (event for event in new_events if event.get("logical_type") == "contract.settled"),
            None,
        )
        defaulted_event = next(
            (event for event in new_events if event.get("logical_type") == "contract.defaulted"),
            None,
        )
        if settled_event is not None:
            payload = settled_event.get("payload") if isinstance(settled_event.get("payload"), dict) else {}
            sid = payload.get("settlement_event_id")
            event_time = _event_time_iso(settled_event, after_now_dt)
            explanation = explain_contract_execution(
                cid,
                observer=observer,
                settlement_event_id=str(sid) if sid else None,
                as_of=event_time,
            )
            if isinstance(explanation, dict) and explanation.get("status") == "ok":
                normalised = _annotate_hypothetical_explanation(
                    _normalise_simulation(explanation, tokens)
                )
                outcomes.append(
                    _outcome_from_explanation(
                        kind="manual_settle",
                        rule_id=None,
                        explanation=normalised,
                        event_ref=tokens.get(str(settled_event.get("event_id"))),
                    )
                )
            else:
                outcomes.append(
                    _synthetic_outcome(
                        kind="manual_settle",
                        rule_id=None,
                        execution_state="receipt_without_explanation",
                        reason=str((explanation or {}).get("status") or "explanation_unavailable"),
                        executed=True,
                        evaluated=None,
                        runs_before=None,
                        executed_at=event_time,
                        terms=terms_version_info,
                        note="试算结算回执已产生，但同快照解释未能生成；不据此补写任何金额。",
                    )
                )
        else:
            outcomes.append(
                _synthetic_outcome(
                    kind="manual_settle",
                    rule_id=None,
                    execution_state="no_new_receipt",
                    reason="no settlement receipt",
                    executed=False,
                    evaluated=None,
                    runs_before=None,
                    executed_at=_iso(after_now_dt),
                    terms=terms_version_info,
                    note=(
                        "手动结算未产生 settled 回执"
                        + ("；试算中发生了违约事件。" if defaulted_event is not None else "。")
                    ),
                )
            )

    # -- primary selection ----------------------------------------------------
    primary: Optional[Dict[str, Any]] = None
    selection_note = ""
    if action == "run_rules":
        if selected_rule is not None:
            primary = next((item for item in outcomes if item.get("rule_id") == selected_rule), None)
            selection_note = "primary selected by requested rule_id; run_rules still simulated all due rules"
        else:
            with_receipts = [item for item in outcomes if item.get("receipt_written")]
            executed = [item for item in with_receipts if item.get("executed")]
            if len(outcomes) == 1:
                primary = outcomes[0]
                selection_note = "only one rule in current terms"
            elif len(executed) == 1:
                primary = executed[0]
                selection_note = "primary selected as the only executed rule"
            elif with_receipts or outcomes:
                primary = (with_receipts or outcomes)[0]
                selection_note = "multiple outcomes; primary is the first by rule order/commit; see outcomes"
    else:
        primary = outcomes[0] if outcomes else None
        selection_note = "manual settle has one outcome"

    # -- derived projections (all from the observer-redacted explanations) ----
    predicted_entries: List[Dict[str, Any]] = []
    predicted_changes_acc: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    predicted_rights: List[Dict[str, Any]] = []
    predicted_cash_total = 0.0
    redacted = bool((formal_exp.get("coverage") or {}).get("redacted"))
    for outcome_index, outcome in enumerate(outcomes):
        exp = outcome.get("explanation")
        if not isinstance(exp, dict):
            continue
        cov = exp.get("coverage") or {}
        redacted = redacted or bool(cov.get("redacted"))
        actual = exp.get("actual") or {}
        try:
            predicted_cash_total += float(actual.get("cash_total") or 0.0)
        except (TypeError, ValueError):
            pass
        for leg in actual.get("legs") or []:
            if not isinstance(leg, dict):
                continue
            predicted_entries.append({"outcome_index": outcome_index, "rule_id": outcome.get("rule_id"), "kind": outcome.get("kind"), "from": leg.get("from"), "to": leg.get("to"), "asset_type": leg.get("asset_type"), "symbol": leg.get("symbol"), "quantity": leg.get("quantity"), "unit": leg.get("unit"), "is_hypothetical": True})
        for change in exp.get("changes") or []:
            if not isinstance(change, dict):
                continue
            key = (
                str(change.get("account")),
                str(change.get("asset_type")),
                str(change.get("symbol")),
            )
            slot = predicted_changes_acc.get(key)
            if slot is None:
                slot = {"account": change.get("account"), "asset_type": change.get("asset_type"), "symbol": change.get("symbol"), "delta": 0.0, "unit": change.get("unit"), "entry_count": 0, "is_hypothetical": True}
                predicted_changes_acc[key] = slot
            try:
                slot["delta"] = float(slot["delta"]) + float(change.get("delta") or 0.0)
            except (TypeError, ValueError):
                pass
            try:
                slot["entry_count"] = int(slot["entry_count"]) + int(change.get("entry_count") or 0)
            except (TypeError, ValueError):
                pass
        for transfer in (exp.get("rights") or {}).get("transfers") or []:
            if not isinstance(transfer, dict):
                continue
            item = dict(transfer)
            item["outcome_index"] = outcome_index
            item["rule_id"] = outcome.get("rule_id")
            item["is_hypothetical"] = True
            predicted_rights.append(item)
    predicted_changes = [predicted_changes_acc[key] for key in sorted(predicted_changes_acc)]

    primary_exp = primary.get("explanation") if isinstance(primary, dict) else None
    projected_status = str(after_row.status or "")
    projected_rule_state = after_row.rule_state if isinstance(after_row.rule_state, dict) else {}
    projected_runs = _rule_runs(projected_rule_state)

    formal_status = str(before_row.status or "")
    formal_runs = _rule_runs(before_row.rule_state)
    changed_runs = {
        rid: {"before": formal_runs.get(rid, 0), "after": projected_runs.get(rid, 0)}
        for rid in sorted(set(formal_runs) | set(projected_runs))
        if formal_runs.get(rid, 0) != projected_runs.get(rid, 0)
    }

    new_event_summaries = [
        {
            "event_ref": tokens.get(str(event.get("event_id"))),
            "event_type": event.get("logical_type"),
            "actor": _event_actor_id(event),
            "occurred_at": event.get("occurred_at"),
            "is_hypothetical": True,
        }
        for event in new_events
    ]

    hypothetical: Dict[str, Any] = {
        "is_hypothetical": True,
        "is_formal_fact": False,
        "label": "假设试算",
        "action": action,
        "rule_id": selected_rule,
        "actor_id": actor_value,
        "executed_at": selected_time_ctx["executed_at"],
        "projected_contract_status": projected_status,
        "projected_rule_state": projected_rule_state,
        "projected_rule_runs": projected_runs,
        "selection": {"rule_id": (primary or {}).get("rule_id"), "primary_state": (primary or {}).get("execution_state"), "note": selection_note},
        "outcomes": outcomes,
        "new_events": new_event_summaries,
        "predicted_entries": predicted_entries,
        "predicted_changes": predicted_changes,
        "predicted_right_transfers": predicted_rights,
        "predicted_cash_total": predicted_cash_total,
        "predicted_right_transfer_count": len(predicted_rights),
        "predicted_new_event_count": len(new_event_summaries),
        "claims_if_simulated": (primary_exp or {}).get("claims"),
        "condition": (primary_exp or {}).get("condition"),
        "formula": (primary_exp or {}).get("formula"),
        "default_evidence": (primary_exp or {}).get("default_evidence"),
        "transfer_evidence": (primary_exp or {}).get("transfer_evidence"),
        "note": "以上均为隔离试算世界中的预计结果，不是正式已发生事实；predicted_entries/predicted_changes/rights 仅来自同快照引擎执行后的事件与账本，并已按观察者权限脱敏。",
    }

    # -- summary --------------------------------------------------------------
    formal_status_text = formal_status or "unknown"
    projected_status_text = projected_status or "unknown"
    parts: List[str] = [
        "假设试算（只读隔离、不写正式账本/事件/消息/时钟；以下均为假设，不是已发生事实）：",
    ]
    actor_label = actor_value or "（空身份）"
    if action == "run_rules":
        rule_label = f"（规则 {primary.get('rule_id')}）" if primary and primary.get("rule_id") else ""
        if selected_rule is not None:
            rule_label = f"（主结果规则 {selected_rule}）"
        parts.append(f"若由 {actor_label} 现在触发 run_rules{rule_label}，")
    else:
        parts.append(f"若由 {actor_label} 现在触发手动 settle，")
    parts.append(_termination_note(action=action, primary=primary))
    if predicted_entries:
        cash_phrase = f"，其中现金合计 {_fmt(predicted_cash_total)} 信用点" if any(
            entry.get("asset_type") == "CASH" for entry in predicted_entries
        ) else ""
        parts.append(f"预计新增分录 {len(predicted_entries)} 笔{cash_phrase}。")
    else:
        parts.append("预计没有新增分录。")
    if predicted_rights:
        parts.append(f"预计权利转移 {len(predicted_rights)} 次（仅为试算，不构成核销/履约证明）。")
    if primary is not None and primary.get("rule_id"):
        parts.append(
            f"该规则执行次数预计由 {primary.get('runs_before')} 变为 {primary.get('runs_after')}。"
        )
    if projected_status != formal_status:
        parts.append(
            f"试算世界中合约状态预计由 {formal_status_text} 变为 {projected_status_text}（仅假设）。"
        )
    else:
        parts.append(
            f"试算世界中合约状态预计保持 {projected_status_text}（仅假设）。"
        )
    parts.append(
        f"正式当前状态为 {formal_status_text}，本次试算未写入任何正式记录，也不承诺未来真实执行结果。"
    )
    if redacted:
        parts.append("部分条件读值、可用量、缺额或原因已按观察者权限脱敏（insufficient_permission）。")
    summary = "".join(parts)

    # -- unknowns / coverage --------------------------------------------------
    unknowns = _unknowns_intro()
    # Preserve gaps that already exist in formal history (for example an old
    # receipt without recorded evidence); never let the trial backfill them.
    # ``no_execution_receipt`` describes the formal pre-trial state only and is
    # replaced by the trial's own outcome/unknown handling.
    _append_unknowns(
        unknowns,
        formal_exp.get("unknowns") or [],
        skip=("no_execution_receipt",),
    )
    for outcome in outcomes:
        exp = outcome.get("explanation")
        if isinstance(exp, dict):
            _append_unknowns(unknowns, exp.get("unknowns") or [])
    if primary is not None and primary.get("execution_state") == "schedule_blocked":
        unknowns.append(
            {
                "code": "schedule_blocked_no_receipt",
                "message": "规则未到期/调度不允许时，系统调度不写逐笔事件；手工触发时的 schedule blocked 回执也不产生分录。",
            }
        )

    outcome_degraded = any(
        bool(((outcome.get("explanation") or {}).get("coverage") or {}).get("degraded"))
        for outcome in outcomes
        if isinstance(outcome.get("explanation"), dict)
    )
    formal_degraded = bool((formal_exp.get("coverage") or {}).get("degraded"))
    degraded = bool(redacted or formal_degraded or outcome_degraded)
    missing: List[str] = []
    for source_cover in [formal_exp.get("coverage") or {}] + [
        (outcome.get("explanation") or {}).get("coverage") or {}
        for outcome in outcomes
        if isinstance(outcome.get("explanation"), dict)
    ]:
        for code in source_cover.get("missing") or []:
            if code not in missing:
                missing.append(code)
    if not new_events:
        if "no_new_receipt" not in missing:
            missing.append("no_new_receipt")
    missing = sorted(set(missing))

    coverage = {
        "scope": "single_action_counterfactual",
        "complete": False,
        "complete_within_declared_scope": not degraded,
        "full_historical_evidence": False,
        "degraded": degraded,
        "redacted": redacted,
        "missing": missing,
        "snapshot": {
            "mode": snapshot_meta.get("mode"),
            "copied_once": True,
            "max_snapshot_bytes": snapshot_meta.get("limit_bytes"),
            "max_snapshot_env": MAX_SNAPSHOT_ENV,
            "temp_location": "system temp directory (removed after call)",
            "read_only_source": snapshot_meta.get("mode") == "sqlite_backup_read_only_source",
        },
        "time": selected_time_ctx,
        "isolation": {"formal_ledger": False, "formal_events": False, "formal_contracts": False, "formal_rights": False, "formal_accounts": False, "formal_clock": False, "official_messages": False, "model_calls": False, "automatic_execution": False, "random_sequence": False},
        "supported": _supported_scope(),
        "not_supported": _not_supported_scope(),
        "notes": [
            "试算只作用于当前已提交快照与当前经济时刻的一次明确动作；不写正式账本/事件/消息/时钟。",
            "formal 区只含正式已发生事实；hypothetical 区全部是隔离快照中的假设结果；两者严格分开。",
            "formal.explanation.control.predicted_if_triggered_now 是既有静态投影；本试算在同一快照上复用真实引擎，结果以 hypothetical 为准。",
            "重复试算在同一快照与同一经济时刻下稳定；运行中的时钟会如实记录实际执行时刻。",
            "旧事件缺少证据时保持 unknown；试算不会回填旧档，也不会把假设试算写成事实。",
        ],
    }

    result: Dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "explanation": EXPLANATION_NAME,
        "audience": "private",
        "observer": "" if observer is None else str(observer),
        "as_of": _iso(as_of_dt) if as_of_dt is not None else _iso(now_dt),
        "status": "ok",
        "summary": summary,
        "request": _request_block(contract_id=cid, action=action, rule_id=selected_rule, actor_id=actor_value, observer=observer, as_of_requested=as_of_dt),
        "formal": formal_block,
        "hypothetical": hypothetical,
        "comparison": {
            "kind": "formal_vs_hypothetical",
            "formal_contract_status": formal_status,
            "projected_contract_status": projected_status,
            "status_would_change": formal_status != projected_status,
            "formal_rule_runs": formal_runs,
            "projected_rule_runs": projected_runs,
            "rule_runs_would_change": changed_runs,
            "predicted_new_ledger_legs": len(predicted_entries),
            "predicted_cash_total": predicted_cash_total,
            "predicted_right_transfers": len(predicted_rights),
            "formal_actual_cash_total": (formal_exp.get("actual_totals") or {}).get("cash_total"),
            "formal_actual_remains_unchanged": True,
            "note": (
                "对照只说明若现在执行会与正式当前状态有哪些差异；实际流水、事件与合约状态保持原样。"
                "试算世界中的“已付”或“已结算”不得说成正式已发生。"
            ),
        },
        "unknowns": unknowns,
        "coverage": coverage,
    }
    result.update(_counterfactual_markers())
    return result
