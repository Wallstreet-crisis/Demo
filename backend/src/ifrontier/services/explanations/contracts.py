from __future__ import annotations

import sqlite3
from collections import defaultdict
from typing import Any, Dict, List, Optional, Sequence, Tuple
from ifrontier.services.game_time import economic_now
from .sources import (
    SCHEMA_VERSION,
    _DEFAULTED_EVENT,
    _EPS,
    _RULE_EVENT,
    _SETTLED_EVENT,
    _contract_authorised,
    _contract_context,
    _denial,
    _event_actor_id,
    _event_summary,
    _fmt,
    _iso,
    _ledger_entries_for_event,
    _load_all_events,
    _norm,
    _parse_dt,
    _public_redaction,
    _query_events_by_settlement_event_id,
    _right_projection_at,
    _settlement_id_unindexable,
    _unit_for,
)
from .terms import (
    _build_terms_timeline,
    _select_terms_for_time,
    _terms_without_memo,
)
from .formula import (
    _extract_transfer_specs,
    _ledger_legs,
)
from .rights import (
    _cycle_graphs,
    _pending_rules,
    _right_transfer_views,
)
from .ledger import (
    _aggregate_changes,
    _event_order,
    _is_visible,
)
from .execution import (
    _build_execution,
)
from .receipts import (
    _compact_execution,
    _control_brief,
    explain_contract_execution,
)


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
    if any((item.get("coverage") or {}).get("redacted") for item in results):
        coverage["complete"] = False
        coverage["full_historical_evidence"] = False
        coverage["degraded"] = True
        coverage["redacted"] = True
        coverage["notes"] = list(coverage["notes"]) + [
            "部分读值/可用量/缺口因观察者权限不足已脱敏（insufficient_permission）；"
            "未披露未授权原值，旧档无证据仍保持 unknown。"
        ]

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
    try:
        candidate_events = _query_events_by_settlement_event_id(event_id)
    except sqlite3.Error:
        # Older SQLite without JSON functions / unexpected table shape: use the
        # original full scan and the same Python filter.
        candidate_events = _load_all_events()
    matching = [
        event
        for event in candidate_events
        if event.get("logical_type") in {_RULE_EVENT, _SETTLED_EVENT, _DEFAULTED_EVENT}
        and str((event.get("payload") or {}).get("settlement_event_id") or "") == event_id
        and _is_visible(event, as_of_dt)
    ]
    entries: Optional[List[Dict[str, Any]]] = None
    if not matching:
        # The indexed lookup covers text/numeric/boolean payload ids and every
        # event-type spelling, but a legacy/corrupt payload could stringify an
        # object/array settlement id (Python repr) in a way SQL cannot index.
        # Only when ledger rows exist (or the id itself is a non-indexable
        # container/scientific form, where a zero-ledger receipt could still
        # select the full contract path) can such a receipt change the response,
        # so fall back to the full scan exactly in that rare case.
        entries = _ledger_entries_for_event(event_id)
        if entries or _settlement_id_unindexable(event_id):
            matching = [
                event
                for event in _load_all_events()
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
    if entries is None:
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
