from __future__ import annotations

"""Narrow, read-only funding pre-check for :meth:`ContractAgent.audit_contract`.

The account report (:mod:`ifrontier.services.account_report`) is a
reconciliation snapshot, not a payment authorization.  This adapter is the
single production consumer used when a player/secretary audits a contract
before signing:

* it reads the actor's own account report (never the counterparty's);
* it extracts only the actor's *statically known, unconditional* cash
  outflows from the audited contract snapshot;
* it compares that amount with the report's available cash and turns any
  shortfall, unmodeled obligation, missing lock model or unreadable report
  into explicit warnings / questions / a risk floor.

Deliberate limits (do not turn these into fake numbers):

* ``terms.transfers`` are executed unconditionally by
  ``ContractService.settle_contract`` (the optional ``condition`` key on a
  legacy transfer is not evaluated there), so static positive CASH outflows
  from the actor are counted as known.
* ``terms.rules`` are only counted when a rule is unconditionally executable
  right now: ``condition is True`` (or omitted), ``schedule.type == "once"``,
  static positive quantity and the rule has not already run according to
  ``rule_state_json``.  Conditional, interval, expression-valued or
  malformed items are reported as **unknown** and never treated as zero.
* Existing obligations/guarantees/collateral/reservations are not modeled by
  the report; they stay unknown.  Open orders are intentions and are never
  deducted as if they were locked cash.
* Nothing here writes accounts, positions, ledger, contracts, events or
  bankruptcy state; settlement still re-checks the ledger at write time.

Call frequency: ``ContractAgent.audit_contract`` is triggered by the player's
contract detail page (on open, after execution, or via "force re-audit") and
is not part of any heartbeat/scheduler/tool loop.  The existing audit cache is
kept, keyed by :func:`funding_fingerprint`; the full report is built only on a
cache miss, an explicit ``force``, or when confirmed cash/contract state
changes.  The only write on an audit is the existing ``contract_agent_context``
cache row.
"""

import hashlib
import json
import math
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from ifrontier.infra.sqlite.db import get_connection
from ifrontier.infra.sqlite.ledger import get_snapshot
from ifrontier.services.account_report import build_account_report

_TERMINAL_STATUSES = {"SETTLED", "DEFAULTED", "TERMINATED", "FAILED"}
_RECENT_CASH_OUTFLOW_LIMIT = 5


def _norm_id(value: Any) -> str:
    return str(value or "").strip().lower()


def _static_positive(value: Any) -> Optional[float]:
    """Return a finite positive number only for a literal quantity.

    Expressions (``{"expr": ...}``), booleans and non-numeric values return
    ``None`` so callers can mark the requirement unknown instead of guessing.
    """

    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def _finite(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _money(value: float) -> str:
    return f"{float(value):,.2f}"


def _tolerance(*values: Optional[float]) -> float:
    magnitude = 1.0
    for value in values:
        if value is None:
            continue
        try:
            magnitude = max(magnitude, abs(float(value)))
        except (TypeError, ValueError):
            continue
    return 1e-9 * magnitude


@dataclass(frozen=True)
class OutflowAnalysis:
    """What the audited contract snapshot says about the actor's cash flow."""

    status: str  # analyzed | terminal | unavailable
    known_cash_outflow: float
    requirement_complete: bool
    unknown_reasons: Tuple[str, ...]
    notes: Tuple[str, ...]
    actor_cash_inflow: float
    noncash_outflows: Tuple[str, ...]
    known_items: Tuple[Dict[str, Any], ...]
    rules_present: bool
    terminal: bool


def _contract_status(contract_snapshot: Any) -> Optional[str]:
    if not isinstance(contract_snapshot, dict):
        return None
    raw = str(contract_snapshot.get("status") or "").strip().upper()
    return raw or None


def _parse_terms(contract_snapshot: Any) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if not isinstance(contract_snapshot, dict):
        return None, "contract_snapshot 不是对象"
    terms = contract_snapshot.get("terms")
    if isinstance(terms, dict):
        return terms, None
    raw = contract_snapshot.get("terms_json")
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return None, "terms_json 不是合法 JSON"
        if isinstance(parsed, dict):
            return parsed, None
        return None, "terms_json 不是对象"
    if "terms" in contract_snapshot and contract_snapshot.get("terms") is not None:
        return None, "terms 不是对象"
    if raw is not None and not isinstance(raw, str):
        return None, "terms_json 不是字符串"
    return None, "快照缺少 terms/terms_json"


def _parse_rule_state(contract_snapshot: Any) -> Tuple[Dict[str, Any], bool]:
    if not isinstance(contract_snapshot, dict):
        return {}, True
    raw = contract_snapshot.get("rule_state_json")
    if raw is None or raw == "":
        return {}, True
    if isinstance(raw, dict):
        return raw, True
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return {}, False
        if isinstance(parsed, dict):
            return parsed, True
    return {}, False


def _rule_consumed(stype: str, runs: int, schedule: Dict[str, Any]) -> bool:
    if stype == "once":
        return runs >= 1
    if stype == "interval":
        max_runs = schedule.get("max_runs")
        if isinstance(max_runs, (int, float)) and not isinstance(max_runs, bool):
            return runs >= int(max_runs)
        return False
    return False


def analyze_contract_outflows(
    *, actor_id: str, contract_snapshot: Dict[str, Any]
) -> OutflowAnalysis:
    """Extract the actor's statically known cash outflows from one snapshot.

    Pure read of the supplied snapshot (no database access).  Unknown remains
    unknown; it is never coerced to zero.
    """

    actor = _norm_id(actor_id)
    status = _contract_status(contract_snapshot)
    if status in _TERMINAL_STATUSES:
        return OutflowAnalysis(
            status="terminal",
            known_cash_outflow=0.0,
            requirement_complete=True,
            unknown_reasons=(),
            notes=(f"合约状态为 {status}（已终结），按“无未来应付款”核验。",),
            actor_cash_inflow=0.0,
            noncash_outflows=(),
            known_items=(),
            rules_present=False,
            terminal=True,
        )

    terms, error = _parse_terms(contract_snapshot)
    if terms is None:
        return OutflowAnalysis(
            status="unavailable",
            known_cash_outflow=0.0,
            requirement_complete=False,
            unknown_reasons=(
                f"{error}；无法静态确定你方现金需求（标记 unknown，不按 0 处理）。",
            ),
            notes=(),
            actor_cash_inflow=0.0,
            noncash_outflows=(),
            known_items=(),
            rules_present=False,
            terminal=False,
        )

    known_outflow = 0.0
    complete = True
    unknown_reasons: List[str] = []
    notes: List[str] = []
    known_items: List[Dict[str, Any]] = []
    noncash: List[str] = []
    actor_inflow = 0.0
    rules_present = False

    def _unknown(reason: str) -> None:
        nonlocal complete
        complete = False
        if reason not in unknown_reasons:
            unknown_reasons.append(reason)

    def _note(note: str) -> None:
        if note not in notes:
            notes.append(note)

    # --- Legacy one-shot transfers (executed unconditionally by settle) -----
    transfers = terms.get("transfers")
    if transfers is not None and not isinstance(transfers, list):
        _unknown("terms.transfers 结构无效，无法确定你方现金支出")
        transfers = []
    for idx, item in enumerate(transfers or []):
        if not isinstance(item, dict):
            _unknown(f"terms.transfers[{idx}] 不是对象，无法确定付款方")
            continue
        from_id = _norm_id(item.get("from"))
        to_id = _norm_id(item.get("to"))
        asset_raw = item.get("asset_type")
        asset = str(asset_raw or "").strip().upper()
        quantity = _static_positive(item.get("quantity"))

        if not from_id:
            _unknown(f"terms.transfers[{idx}] 缺少付款方，无法确定是否属于你方")
            continue
        if from_id != actor:
            if to_id == actor and asset == "CASH" and quantity is not None:
                actor_inflow += quantity
            continue

        if asset_raw is None or asset == "":
            _unknown(f"terms.transfers[{idx}] 缺少 asset_type，无法判断是否现金支出")
            continue
        if asset != "CASH":
            noncash.append(f"{asset}:{item.get('symbol')}")
            continue
        if quantity is None:
            _unknown(
                f"terms.transfers[{idx}] 现金金额为动态表达式或无效值，无法静态确定"
            )
            continue
        known_outflow += quantity
        known_items.append(
            {
                "source": f"transfers[{idx}]",
                "quantity": quantity,
                "legacy_condition_present": "condition" in item,
            }
        )
        if "condition" in item:
            _note(
                "legacy transfers[].condition 不参与 settle_contract 求值；"
                "该笔按实际结算的无条件转账计入确定支出。"
            )

    # --- Rules (only unconditional, not-yet-executed, static transfers) ----
    rules = terms.get("rules")
    if rules is not None and not isinstance(rules, list):
        _unknown("terms.rules 结构无效，无法确定你方现金支出")
        rules = []
    rule_list = list(rules or [])
    rules_present = bool(rule_list)
    rule_state, rule_state_ok = _parse_rule_state(contract_snapshot)
    if rule_list and not rule_state_ok:
        _unknown("rule_state_json 无法解析，无法确定规则是否已经执行")

    for ridx, rule in enumerate(rule_list):
        if not isinstance(rule, dict):
            _unknown(f"terms.rules[{ridx}] 不是对象，无法确定其付款方")
            continue
        rule_id = str(rule.get("rule_id") or "").strip()
        rule_label = rule_id or f"#{ridx}"
        actions = rule.get("actions")
        if not isinstance(actions, dict):
            _unknown(f"规则 {rule_label} 缺少有效 actions，无法确定其付款方")
            continue
        transfer_list = actions.get("transfers")
        if transfer_list is None:
            continue
        if not isinstance(transfer_list, list):
            _unknown(f"规则 {rule_label} 的 actions.transfers 结构无效")
            continue

        condition = rule.get("condition", True)
        schedule_raw = rule.get("schedule")
        schedule = schedule_raw if isinstance(schedule_raw, dict) else {"type": "once"}
        if schedule_raw is not None and not isinstance(schedule_raw, dict):
            _unknown(f"规则 {rule_label} 的 schedule 结构无效")
            schedule = {}
        stype = str(schedule.get("type") or "once").strip().lower()

        runs = 0
        if rule_state_ok and rule_id:
            state = rule_state.get(rule_id)
            if isinstance(state, dict):
                try:
                    runs = int(state.get("runs") or 0)
                except (TypeError, ValueError):
                    _unknown(f"规则 {rule_label} 的已执行次数无法解析")
                    rule_state_ok = False
        consumed = rule_state_ok and _rule_consumed(stype, runs, schedule)
        deterministic = (condition is True) and (stype == "once") and bool(rule_state_ok)

        for tidx, item in enumerate(transfer_list):
            if not isinstance(item, dict):
                _unknown(f"规则 {rule_label} 的 transfers[{tidx}] 不是对象")
                continue
            from_id = _norm_id(item.get("from"))
            to_id = _norm_id(item.get("to"))
            asset_raw = item.get("asset_type")
            asset = str(asset_raw or "").strip().upper()
            quantity = _static_positive(item.get("quantity"))

            if not from_id:
                _unknown(f"规则 {rule_label} 的 transfers[{tidx}] 缺少付款方")
                continue
            if from_id != actor:
                if to_id == actor and asset == "CASH" and quantity is not None:
                    actor_inflow += quantity
                continue
            if consumed:
                # A once/limited rule that already ran has no future payment;
                # do not re-add it to the requirement (frontend re-audits after
                # execution, when cash has already been debited).
                continue
            if asset_raw is None or asset == "":
                _unknown(f"规则 {rule_label} 缺少 asset_type，无法判断是否现金支出")
                continue
            if asset != "CASH":
                noncash.append(f"{asset}:{item.get('symbol')}")
                continue
            if quantity is None:
                _unknown(
                    f"规则 {rule_label} 的现金金额为动态表达式或无效值，无法静态确定"
                )
                continue
            if not rule_state_ok:
                # Already flagged as unknown above; do not guess whether the
                # rule has already been consumed.
                continue
            if deterministic:
                known_outflow += quantity
                known_items.append(
                    {"source": f"rules[{rule_label}]", "quantity": quantity}
                )
            else:
                _unknown(
                    f"规则 {rule_label} 为附条件/定时/动态计划（condition={condition!r}, "
                    f"schedule={stype!r}），未计入确定现金支出"
                )

    if not complete and not unknown_reasons:
        _unknown("存在无法静态求值的付款条款；不按 0 处理")

    return OutflowAnalysis(
        status="analyzed",
        known_cash_outflow=float(known_outflow),
        requirement_complete=bool(complete),
        unknown_reasons=tuple(unknown_reasons),
        notes=tuple(notes),
        actor_cash_inflow=float(actor_inflow),
        noncash_outflows=tuple(dict.fromkeys(noncash)),
        known_items=tuple(known_items),
        rules_present=rules_present,
        terminal=False,
    )


@dataclass(frozen=True)
class ContractFundingAssessment:
    """Compact funding verdict attached to one contract audit."""

    account_id: str
    status: str  # shortfall | sufficient | unknown | no_known_outflow | report_unavailable
    report_version: Optional[str]
    valuation_time: Optional[str]
    cash_balance: Optional[float]
    available_cash: Optional[float]
    known_cash_required: float
    requirement_complete: bool
    shortfall: Optional[float]
    cash_inflow_not_counted: float
    unknown_reasons: Tuple[str, ...]
    lock_model: Dict[str, Any]
    obligations_status: Optional[str]
    guarantees_status: Optional[str]
    net_worth_status: Optional[str]
    contract_inventory: Dict[str, Any]
    open_orders: Dict[str, Any]
    warnings: Tuple[str, ...]
    issues: Tuple[str, ...]
    questions: Tuple[str, ...]
    summary: str
    risk_floor: str
    cash_trail: Dict[str, Any]
    error: Optional[str]

    def to_evidence(self) -> Dict[str, Any]:
        """Compact JSON-safe evidence for the auditor model.

        Deliberately excludes the full report (positions, full ledger rows,
        open-order items, asset-side detail).  Only the actor's own funding
        facts are present.
        """

        return {
            "report_version": self.report_version,
            "account_id": self.account_id,
            "valuation_time": self.valuation_time,
            "status": self.status,
            "risk_floor": self.risk_floor,
            "cash_balance": self.cash_balance,
            "available_cash": self.available_cash,
            "known_cash_required": self.known_cash_required,
            "requirement_complete": self.requirement_complete,
            "shortfall": self.shortfall,
            "cash_inflow_not_counted": self.cash_inflow_not_counted,
            "unknown_reasons": list(self.unknown_reasons),
            "lock_model": {
                "modeled": self.lock_model.get("modeled"),
                "reservation_model_available": self.lock_model.get(
                    "reservation_model_available"
                ),
                "reserved": self.lock_model.get("reserved"),
                "deducted": self.lock_model.get("deducted"),
                "status": self.lock_model.get("status"),
                "detected_schema_markers": self.lock_model.get(
                    "detected_schema_markers", []
                ),
            },
            "obligations_status": self.obligations_status,
            "guarantees_status": self.guarantees_status,
            "net_worth_status": self.net_worth_status,
            "contract_inventory": {
                "involving_account": self.contract_inventory.get("involving_account"),
                "active_involving_account": self.contract_inventory.get(
                    "active_involving_account"
                ),
            },
            "open_orders": {
                "count": self.open_orders.get("count"),
                "modeled_as_locks": self.open_orders.get("modeled_as_locks"),
                "cash_exposure_exceeds_available_cash": self.open_orders.get(
                    "cash_exposure_exceeds_available_cash"
                ),
            },
            "warnings": list(self.warnings),
            "cash_trail": self.cash_trail,
            "error": self.error,
        }


def _recent_cash_outflows(report: Dict[str, Any]) -> List[Dict[str, Any]]:
    reconciliation = report.get("reconciliation") or {}
    entries = reconciliation.get("ledger_entries") or []
    out: List[Dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("asset_type") or "").strip().upper() != "CASH":
            continue
        delta = _finite(entry.get("delta"))
        if delta is None or delta >= 0:
            continue
        out.append({"delta": float(delta), "created_at": entry.get("created_at")})
        if len(out) >= _RECENT_CASH_OUTFLOW_LIMIT:
            break
    return out


def _build_cash_trail(report: Dict[str, Any]) -> Dict[str, Any]:
    reconciliation = report.get("reconciliation") or {}
    recon_cash = reconciliation.get("cash") or {}
    recent = _recent_cash_outflows(report)
    return {
        "cash_balance": _finite(recon_cash.get("book_cash")),
        "ledger_cash_delta_sum": _finite(recon_cash.get("ledger_cash_delta_sum")),
        "unrecorded_cash": _finite(recon_cash.get("unrecorded_cash")),
        "ledger_entry_count": reconciliation.get("ledger_entry_count"),
        "recent_cash_outflows": recent,
    }


def _trail_text(trail: Dict[str, Any]) -> str:
    recent = trail.get("recent_cash_outflows") or []
    deltas = [
        _money(item["delta"])
        for item in recent
        if isinstance(item, dict) and _finite(item.get("delta")) is not None
    ]
    return "、".join(deltas) if deltas else "无已记录现金流出"


def assess_contract_funding(
    *,
    actor_id: str,
    contract_snapshot: Dict[str, Any],
    now: Any = None,
    ledger_limit: int = 200,
) -> ContractFundingAssessment:
    """Build the funding verdict for one audit from the actor's own report."""

    actor = _norm_id(actor_id)
    analysis = analyze_contract_outflows(
        actor_id=actor, contract_snapshot=contract_snapshot
    )
    report: Optional[Dict[str, Any]] = None
    report_error: Optional[str] = None
    try:
        report = build_account_report(actor, now=now, ledger_limit=ledger_limit)
    except Exception as exc:  # noqa: BLE001 - audit must survive a bad report
        report_error = f"{type(exc).__name__}: {exc}"

    # ------------------------------------------------------------------
    # Report unavailable: never invent cash.
    # ------------------------------------------------------------------
    if report is None:
        issues: List[str] = [
            f"资金核验不可用：无法读取账户 {actor} 的只读账户报告（{report_error}）；"
            "不能确认可用现金（不是 0），请先确认账户与估值完整后再判断可承受性。"
        ]
        if analysis.known_cash_outflow > 0:
            issues.append(
                f"本合约已知需你支付现金 {_money(analysis.known_cash_outflow)} 元；"
                "因报告不可用，无法核验当前可用现金或缺口。"
            )
        if analysis.unknown_reasons:
            issues.extend(
                f"现金需求未知：{reason}" for reason in analysis.unknown_reasons
            )
        summary = (
            f"资金核验不可用：无法读取账户 {actor} 的只读报告（{report_error}）；"
            "不能确认可用现金（不是 0）。"
        )
        return ContractFundingAssessment(
            account_id=actor,
            status="report_unavailable",
            report_version=None,
            valuation_time=None,
            cash_balance=None,
            available_cash=None,
            known_cash_required=float(analysis.known_cash_outflow),
            requirement_complete=bool(analysis.requirement_complete),
            shortfall=None,
            cash_inflow_not_counted=float(analysis.actor_cash_inflow),
            unknown_reasons=tuple(analysis.unknown_reasons),
            lock_model={"modeled": False, "reserved": None, "deducted": 0.0},
            obligations_status=None,
            guarantees_status=None,
            net_worth_status=None,
            contract_inventory={},
            open_orders={},
            warnings=(),
            issues=tuple(issues),
            questions=(
                f"请确认账户 {actor} 存在且估值完整，或稍后重新发起审计。",
            ),
            summary=summary,
            risk_floor="MEDIUM",
            cash_trail={},
            error=report_error,
        )

    # ------------------------------------------------------------------
    # Report available: read only the facts this funding check needs.
    # ------------------------------------------------------------------
    cash_block = report.get("cash") or {}
    available_block = cash_block.get("available") or {}
    available_cash = _finite(available_block.get("amount"))
    if available_cash is None:
        available_cash = _finite(cash_block.get("balance"))
    cash_balance = _finite(cash_block.get("balance"))
    if cash_balance is None:
        cash_balance = available_cash

    lock_model = dict(available_block.get("lock_model") or {})
    lock_model["modeled"] = bool(available_block.get("modeled"))
    lock_model["reservation_model_available"] = bool(
        lock_model.get("reservation_model_available")
    )
    lock_model["reserved"] = available_block.get("reserved")
    lock_model["deducted"] = available_block.get("deducted")
    lock_model["status"] = available_block.get("status")
    lock_model["detected_schema_markers"] = list(
        lock_model.get("detected_schema_markers") or []
    )

    obligations = report.get("obligations") or {}
    guarantees = report.get("guarantees") or {}
    net_worth = report.get("net_worth") or {}
    open_orders = report.get("open_orders") or {}
    contract_inventory = obligations.get("contract_inventory") or {}
    warnings = tuple(
        str(item.get("code"))
        for item in (report.get("warnings") or [])
        if isinstance(item, dict) and item.get("code")
    )
    cash_trail = _build_cash_trail(report)
    trail_text = _trail_text(cash_trail)

    known_required = float(analysis.known_cash_outflow)
    requirement_complete = bool(analysis.requirement_complete)
    tolerance = _tolerance(known_required, available_cash)
    known_shortfall = 0.0
    if (
        available_cash is not None
        and known_required > available_cash + tolerance
    ):
        known_shortfall = float(known_required - available_cash)

    if available_cash is None:
        status = "report_unavailable"
        report_error = "账户报告缺少可用的现金余额"
        shortfall: Optional[float] = None
        risk_floor = "MEDIUM"
    elif known_shortfall > 0:
        status = "shortfall"
        shortfall = known_shortfall
        risk_floor = "HIGH"
    elif not requirement_complete:
        status = "unknown"
        shortfall = None
        risk_floor = "MEDIUM"
    elif known_required > 0:
        status = "sufficient"
        shortfall = 0.0
        risk_floor = "MEDIUM"
    else:
        status = "no_known_outflow"
        shortfall = 0.0
        risk_floor = "LOW"

    open_exposure_exceeds = bool(
        open_orders.get("cash_exposure_exceeds_available_cash")
    )
    if open_exposure_exceeds and status != "shortfall":
        risk_floor = "MEDIUM" if risk_floor == "LOW" else risk_floor

    # ------------------------------------------------------------------
    # Deterministic warnings (always explain unmodeled facts).
    # ------------------------------------------------------------------
    issues = []
    questions: List[str] = []

    if available_cash is not None:
        available_text = _money(available_cash)
        reviewed_at = str(report.get("valuation_time") or "")
        if status == "shortfall":
            required_text = _money(known_required)
            shortfall_text = _money(known_shortfall)
            issues.append(
                f"资金缺口：账户 {actor} 可用现金 {available_text} 元，"
                f"本合约确定要求你支付现金 {required_text} 元，"
                f"缺口 {shortfall_text} 元。"
            )
            issues.append(
                f"缺口来源：可用现金 {available_text} 元来自只读账户报告"
                f"（{reviewed_at}）；账面现金 {_money(cash_balance or 0.0)} 元，"
                f"已记录 CASH 分录净额 {_money(cash_trail.get('ledger_cash_delta_sum') or 0.0)} 元"
                f"（期初/未入账 {_money(cash_trail.get('unrecorded_cash') or 0.0)} 元；"
                f"近期已记录现金流出 {trail_text}）。"
                f"缺口由本合约确定支出 {required_text} 元超过可用现金 "
                f"{available_text} 元产生；未建模的债务/担保/冻结未计入，"
                "实际结算时仍按账本重新校验，可能部分履约或违约"
                "（DEFAULT_PARTIAL_FILL）。"
            )
            questions.append(
                f"本合约确定支出 {required_text} 元超过可用现金 {available_text} 元"
                f"（缺口 {shortfall_text} 元）：请先补充资金、降低报价或分期，"
                "或改由其他方承担该费用后再签署。"
            )
        elif status == "sufficient":
            required_text = _money(known_required)
            issues.append(
                f"资金核验：账户 {actor} 可用现金 {available_text} 元，"
                f"本合约已知需你支付现金 {required_text} 元，当前账面可覆盖；"
                "但报告不冻结资金，其他合约/挂单/未知义务可能先占用现金。"
            )
            questions.append(
                f"本合约需支付 {required_text} 元，当前可用现金 {available_text} 元"
                "仅为读取时点余额；签署或结算前是否已确认资金不会被其他合约或挂单先扣减？"
            )
        elif status == "unknown":
            reasons_text = "；".join(analysis.unknown_reasons) or "条款无法静态求值"
            if known_required > 0:
                issues.append(
                    f"现金需求部分未知：可静态确认的支出为 {_money(known_required)} 元"
                    f"（可用现金 {available_text} 元，已覆盖）；"
                    f"另有未确定支出未计入（不是 0）：{reasons_text}。"
                )
            else:
                issues.append(
                    f"现金需求未知：{reasons_text}；"
                    f"可用现金 {available_text} 元，但无法据此判断是否可承受，"
                    "未确定支出不按 0 处理。"
                )
            questions.append(
                "本合约含规则/附条件/动态金额或无法解析的付款条款：请明确最大可能现金支出、"
                "触发条件与是否由其他方承担。"
            )
        else:
            issues.append(
                f"资金核验：账户 {actor} 可用现金 {available_text} 元；"
                "本合约未发现你方确定的无条件现金支出（规则/附条件付款已单独标记 unknown）。"
            )

    # Unmodeled obligations / guarantees / net worth (always explicit).
    issues.append(
        "未知义务：到期应付/应收、担保与或有承诺、抵押/质押当前未建模"
        f"（obligations={obligations.get('status')}, "
        f"guarantees={guarantees.get('status')}, net_worth={net_worth.get('status')}）；"
        "本次不把它们当作 0，也不能据此认定净值或最终偿付能力。"
    )

    # Lock / reservation model (always explicit; reserved=null is unknown).
    if not lock_model["modeled"]:
        markers = lock_model["detected_schema_markers"]
        if markers:
            marker_names = ", ".join(
                sorted(
                    {
                        f"{item.get('table')}.{item.get('name')}"
                        for item in markers
                        if isinstance(item, dict)
                    }
                )
            )
            issues.append(
                "无锁资模型：报告检测到疑似锁资 schema 标记"
                f"（{marker_names}），但当前没有可安全解释并扣减的冻结/预留模型"
                "（RESERVATION_MODEL_AVAILABLE=False）；报告未扣减任何金额，"
                "reserved=null 表示未知（不是零），可用现金可能被高估；"
                "未成交挂单只是意向，不冻结现金。"
            )
        else:
            issues.append(
                "无锁资模型：当前 schema 不存在冻结/预留/保证金/托管/抵押模型，"
                "挂单也不锁定资金；可用现金按账面余额列示且未扣减，"
                "reserved=null 表示未知（不是零），无法识别未建模冻结；"
                "未成交挂单只是意向，不冻结现金。"
            )
    else:
        issues.append(
            "锁资模型：报告标记为已建模，可用现金已按报告扣减 "
            f"reserved={lock_model.get('reserved')}。"
        )

    # Other contracts involving the actor (obligations are unknown, not zero).
    active_involving = _finite(contract_inventory.get("active_involving_account"))
    involving = _finite(contract_inventory.get("involving_account"))
    if active_involving and active_involving > 0:
        issues.append(
            f"未建模义务：你名下还有 {int(active_involving)} 份其他 ACTIVE 合约"
            f"（共 {int(involving or 0)} 份涉及你）；其 terms/rules 未静态求值，"
            "可能包含未计入的付款义务，报告标记为 unknown（不是 0）。"
        )
    elif involving and involving > 0:
        issues.append(
            f"未建模义务：共有 {int(involving)} 份合约涉及你；其到期义务未建模"
            "（unknown，不是 0）。"
        )

    # Open orders: intentions, not locked funds.
    if open_orders.get("available") and (open_orders.get("count") or 0) > 0:
        if open_exposure_exceeds:
            issues.append(
                f"挂单未锁资：存在 {open_orders.get('count')} 笔未成交限价单，"
                "未成交 BUY 名义金额合计已超过可用现金；当前撮合不冻结现金，"
                "全部成交时可能因现金不足失败，本报告不把挂单当作已冻结资产。"
            )
        else:
            issues.append(
                f"挂单未锁资：存在 {open_orders.get('count')} 笔未成交限价单；"
                "当前撮合不冻结现金，报告未扣减，也不把挂单意向当作已冻结资产。"
            )

    # Actor's own unknown/dynamic terms, and inflows that are not cash yet.
    if analysis.unknown_reasons:
        already = "；".join(analysis.unknown_reasons)
        if status != "unknown":
            issues.append(f"现金需求不确定项：{already}（未计入已知支出，不是 0）。")
    if analysis.actor_cash_inflow > 0:
        issues.append(
            f"应收未计入：本合约约定向你转入 {_money(analysis.actor_cash_inflow)} 元现金，"
            "但尚未到账且可能附条件；报告不把未来应收当现款，未用于覆盖你方当前支出。"
        )
    if analysis.noncash_outflows:
        issues.append(
            "非现金义务：本合约要求你方转出 "
            f"{', '.join(analysis.noncash_outflows)}；本次只核验现金，非现金资产未估值。"
        )
    for note in analysis.notes:
        issues.append(f"条款说明：{note}")

    # A short gap question about unknown liabilities for the actor's own check.
    if status in {"sufficient", "shortfall"}:
        questions.append(
            "报告显示到期应付/应收、担保与冻结未建模；是否存在未告知的债务、担保或冻结"
            "（本次不按 0 处理，也不从可用现金中扣除）？"
        )

    # Deduplicate while preserving order.
    def _dedupe(items: List[str]) -> Tuple[str, ...]:
        seen: List[str] = []
        for raw in items:
            text = str(raw).strip()
            if text and text not in seen:
                seen.append(text)
        return tuple(seen)

    issues_t = _dedupe(issues)
    questions_t = _dedupe(questions)

    # ------------------------------------------------------------------
    # Headline summary (always contains the decisive numbers).
    # ------------------------------------------------------------------
    if status == "shortfall":
        summary = (
            f"资金核验：账户 {actor} 可用现金 {_money(available_cash or 0.0)} 元"
            "（账面现金，未扣减任何冻结/预留）；"
            f"本合约确定需你支付 {_money(known_required)} 元，"
            f"资金缺口 {_money(known_shortfall)} 元。"
            f"来源：账面现金 {_money(cash_balance or 0.0)} 元减去已记录现金支出"
            f"（近期流出 {trail_text}）后不足；"
            "未知债务/担保/冻结未计入（unknown，非 0）。"
        )
    elif status == "sufficient":
        summary = (
            f"资金核验：账户 {actor} 可用现金 {_money(available_cash or 0.0)} 元，"
            f"覆盖本合约已知需支付 {_money(known_required)} 元；"
            "但无锁资模型、未知债务/担保未建模（unknown，非 0），"
            "实际签署/结算时仍以账本重新校验为准。"
        )
    elif status == "unknown":
        reasons_text = "；".join(analysis.unknown_reasons) or "条款无法静态求值"
        summary = (
            f"资金核验：账户 {actor} 可用现金 {_money(available_cash or 0.0)} 元；"
            f"本合约现金需求无法静态确定（{reasons_text}），标记 unknown，不按 0；"
            "不能据此判断可承受。"
        )
    elif status == "no_known_outflow":
        summary = (
            f"资金核验：账户 {actor} 可用现金 {_money(available_cash or 0.0)} 元；"
            "本合约未发现你方确定的无条件现金支出。"
            "无锁资模型，未知债务/担保未建模（unknown，非 0）。"
        )
    else:
        summary = (
            f"资金核验不可用：账户 {actor} 的报告缺少可用现金余额；"
            "不能确认可用现金（不是 0）。"
        )

    return ContractFundingAssessment(
        account_id=actor,
        status=status,
        report_version=str(report.get("report_version") or "") or None,
        valuation_time=str(report.get("valuation_time") or "") or None,
        cash_balance=cash_balance,
        available_cash=available_cash,
        known_cash_required=known_required,
        requirement_complete=requirement_complete,
        shortfall=shortfall,
        cash_inflow_not_counted=float(analysis.actor_cash_inflow),
        unknown_reasons=tuple(analysis.unknown_reasons),
        lock_model=lock_model,
        obligations_status=str(obligations.get("status") or "") or None,
        guarantees_status=str(guarantees.get("status") or "") or None,
        net_worth_status=str(net_worth.get("status") or "") or None,
        contract_inventory=dict(contract_inventory),
        open_orders=dict(open_orders),
        warnings=warnings,
        issues=issues_t,
        questions=questions_t,
        summary=summary,
        risk_floor=risk_floor,
        cash_trail=cash_trail,
        error=report_error,
    )


def funding_fingerprint(
    *, actor_id: str, contract_snapshot: Dict[str, Any]
) -> str:
    """Cheap cache key for the funding verdict in one audit.

    Called on *every* audit request (including cache hits), so it only reads
    the actor's cash snapshot and a few row counts.  The full account report
    is built only on a cache miss or when this fingerprint changes.  Returns
    ``"unavailable"`` when any cheap read fails; callers must then recompute
    instead of trusting a cached result.
    """

    actor = _norm_id(actor_id)
    analysis = analyze_contract_outflows(
        actor_id=actor, contract_snapshot=contract_snapshot
    )
    try:
        snap = get_snapshot(actor)
        cash = _finite(snap.cash)
        account_status = str(getattr(snap, "status", "") or "")
        conn = get_connection()
        ledger_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM ledger_entries WHERE account_id = ?",
                (actor,),
            ).fetchone()[0]
        )
        open_orders = int(
            conn.execute(
                "SELECT COUNT(*) FROM orders WHERE account_id = ? "
                "AND order_type = 'LIMIT' AND status IN ('OPEN', 'PARTIAL_FILLED')",
                (actor,),
            ).fetchone()[0]
        )
        row = conn.execute(
            "SELECT COUNT(*) AS total, "
            "COALESCE(SUM(CASE WHEN status = 'ACTIVE' THEN 1 ELSE 0 END), 0) AS active "
            "FROM contracts"
        ).fetchone()
        contracts_total = int(row[0] or 0)
        contracts_active = int(row[1] or 0)
    except Exception:  # noqa: BLE001 - missing tables/account: recompute, never stale
        return "unavailable"

    payload = {
        "actor": actor,
        "account_status": account_status,
        "cash": cash,
        "ledger_count": ledger_count,
        "open_orders": open_orders,
        "contracts_total": contracts_total,
        "contracts_active": contracts_active,
        "contract_status": _contract_status(contract_snapshot),
        "known_outflow": analysis.known_cash_outflow,
        "requirement_complete": analysis.requirement_complete,
        "unknown_reasons": list(analysis.unknown_reasons),
        "terminal": analysis.terminal,
        "inflow": analysis.actor_cash_inflow,
        "noncash": list(analysis.noncash_outflows),
        "notes": list(analysis.notes),
    }
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(blob.encode("utf-8")).hexdigest()


__all__ = [
    "ContractFundingAssessment",
    "OutflowAnalysis",
    "analyze_contract_outflows",
    "assess_contract_funding",
    "funding_fingerprint",
]
