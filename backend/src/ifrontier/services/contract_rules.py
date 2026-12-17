from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import json

from ifrontier.infra.sqlite.contracts import get_contract
from ifrontier.infra.sqlite.ledger import ContractTransfer, get_snapshot
from ifrontier.infra.sqlite.market import get_last_price
from ifrontier.services.game_time import economic_now, parse_time_utc


@dataclass(frozen=True)
class RuleExecutionResult:
    rule_id: str
    evaluated: bool
    executed: bool
    reason: str | None = None


MAX_RULE_RUNS_HARD_LIMIT = 10000


def _trace_read(trace: Dict[str, Any] | None, ref: str, value: Any) -> None:
    """Record a variable read actually used by this evaluation (deduplicated)."""
    if trace is None:
        return
    reads = trace.setdefault("reads", [])
    if not any(str(item.get("ref")) == str(ref) for item in reads):
        reads.append({"ref": str(ref), "value": value})


def resolve_var(var: str, trace: Dict[str, Any] | None = None) -> float:
    """Resolve variable in a safe whitelist way.

    Supported:
    - cash:<account_id>
    - pos:<account_id>:<symbol>
    """

    if not isinstance(var, str) or ":" not in var:
        raise ValueError("invalid var")

    # Restricted attestation result references are read-only *strings* and are
    # handled only as direct ==/!= operands in eval_condition.  Any other use
    # (arithmetic, quantity, ordering, ...) must fail closed, never become 0.
    if var.startswith("attestation:"):
        raise ValueError(
            "attestation references are read-only strings; use them only as direct "
            "==/!= operands in a rule condition"
        )

    # 特判 contract.* 变量（使用点号命名空间）：
    # - contract.status:<contract_id>
    # - contract.runs:<contract_id>:<rule_id>
    if var.startswith("contract.status:"):
        # status 本身在 eval_condition 中按字符串处理，这里返回 NaN 仅用于占位，防止被当作数值使用
        # 真正的状态字符串由 _eval_contract_status 获取
        return float("nan")

    if var.startswith("contract.runs:"):
        # var 形如 "contract.runs:<cid>:<rule_id>"
        try:
            _prefix, cid, rule_id = var.split(":", 2)
        except ValueError as exc:
            raise ValueError("invalid contract.runs var") from exc

        contract = get_contract(cid)
        if contract is None:
            raise ValueError("contract not found")

        state_json = str(contract.rule_state_json or "{}")
        try:
            state = json.loads(state_json) if state_json else {}
        except json.JSONDecodeError as exc:
            raise ValueError("invalid contract rule_state_json") from exc
        if not isinstance(state, dict):
            raise ValueError("invalid contract rule_state_json")
        runs = 0
        rule_state = state.get(rule_id)
        if isinstance(rule_state, dict) and "runs" in rule_state:
            runs = int(rule_state.get("runs") or 0)
        _trace_read(trace, var, runs)
        return float(runs)

    kind, rest = var.split(":", 1)
    kind = kind.strip()

    if kind == "cash":
        account_id = str(rest).lower()
        snap = get_snapshot(account_id)
        value = float(snap.cash)
        _trace_read(trace, var, value)
        return value

    if kind == "pos":
        # pos:<account_id>:<symbol>  (account_id itself may contain ':')
        rest_s = str(rest)
        if ":" not in rest_s:
            raise ValueError("pos var requires symbol")
        account_id, symbol = rest_s.rsplit(":", 1)
        snap = get_snapshot(str(account_id).lower())
        value = float(snap.positions.get(str(symbol).upper(), 0.0))
        _trace_read(trace, var, value)
        return value

    # 预留空间：价格/盘口/波动率/外部数据等，由上层数据网关实现
    if kind == "price":
        symbol = rest
        last = get_last_price(symbol)
        if last is None:
            raise ValueError("price not available")
        value = float(last)
        _trace_read(trace, var, value)
        return value
    if kind == "book":
        raise ValueError("order book variables not implemented yet")
    if kind == "vol":
        raise ValueError("volatility variables not implemented yet")
    if kind == "ext":
        raise ValueError("external data variables not implemented yet")

    raise ValueError("invalid var")


def _attestation_ref_of_operand(operand: Any) -> str | None:
    """Return ``attestation:<digest>`` if the operand is such a variable.

    Mirrors ``attestation_contract_refs.attestation_ref_of_operand`` without
    importing the attestation modules: legacy conditions keep their old import
    footprint and evaluation path.
    """

    if not isinstance(operand, dict):
        return None
    if "var" in operand:
        raw = operand.get("var")
        if isinstance(raw, str) and raw.startswith("attestation:"):
            return raw
        return None
    if operand.get("op") == "var":
        args = operand.get("args")
        raw_text: str | None = None
        if isinstance(args, str):
            raw_text = args
        elif isinstance(args, list) and len(args) == 1 and isinstance(args[0], str):
            raw_text = args[0]
        elif isinstance(args, dict) and isinstance(args.get("var"), str):
            raw_text = args["var"]
        if raw_text is not None and raw_text.startswith("attestation:"):
            return raw_text
    return None


def _contains_attestation_ref(node: Any) -> bool:
    """Whether an operand/expression nests an attestation reference anywhere."""

    if _attestation_ref_of_operand(node) is not None:
        return True
    if isinstance(node, dict):
        return any(_contains_attestation_ref(value) for value in node.values())
    if isinstance(node, list):
        return any(_contains_attestation_ref(item) for item in node)
    return False


def eval_condition(
    expr: Any,
    trace: Dict[str, Any] | None = None,
    *,
    attestation: Any = None,
) -> bool:
    """Evaluate a JSON condition expression.

    Grammar (subset):
    - {"op": "and", "args": [expr, ...]}
    - {"op": "or", "args": [expr, ...]}
    - {"op": "not", "arg": expr}
    - {"op": "=="|"!="|">"|">="|"<"|"<=", "left": value, "right": value}

    Value:
    - {"var": "cash:user:alice"} or {"var": "pos:user:alice:BLUEGOLD"}
    - number

    Restricted extension (design 18 E01 §5): a read-only string variable
    ``{"var": "attestation:<binding_digest>"}`` may appear only as a direct
    operand of ``==`` / ``!=``, compared with a string constant or another
    attestation variable.  ``attestation`` must be an
    ``AttestationEvaluationContext`` supplied by the contract rule runner; it
    resolves declared bindings read-only as of the execution's economic time.
    Any arithmetic/ordering/amount use raises ``ValueError`` (fail closed).
    """

    if isinstance(expr, bool):
        return expr

    if not isinstance(expr, dict):
        raise ValueError("invalid condition")

    op = str(expr.get("op") or "")

    if op in {"and", "or"}:
        args = expr.get("args")
        if not isinstance(args, list) or not args:
            raise ValueError("invalid args")
        vals = [eval_condition(a, trace, attestation=attestation) for a in args]
        return all(vals) if op == "and" else any(vals)

    if op == "not":
        return not eval_condition(expr.get("arg"), trace, attestation=attestation)

    if op in {"==", "!=", ">", ">=", "<", "<="}:
        left_raw = expr.get("left")
        right_raw = expr.get("right")

        # Restricted attestation result comparison: string equality only, with
        # a string constant or another attestation variable as the other side.
        left_att = _attestation_ref_of_operand(left_raw)
        right_att = _attestation_ref_of_operand(right_raw)
        if left_att is not None or right_att is not None:
            if op not in {"==", "!="}:
                raise ValueError(
                    "attestation references only support == or != comparisons"
                )
            if attestation is None:
                raise ValueError(
                    "attestation reference requires the contract execution context"
                )
            from ifrontier.services import attestation_contract_refs as attestation_refs

            if left_att is not None:
                left_val = attestation_refs.evaluate_ref(left_att, attestation)
                _trace_read(trace, left_att, left_val)
            else:
                if not isinstance(left_raw, str):
                    raise ValueError(
                        "attestation comparisons only allow a string constant or "
                        "another attestation variable on the other side"
                    )
                left_val = left_raw
            if right_att is not None:
                right_val = attestation_refs.evaluate_ref(right_att, attestation)
                _trace_read(trace, right_att, right_val)
            else:
                if not isinstance(right_raw, str):
                    raise ValueError(
                        "attestation comparisons only allow a string constant or "
                        "another attestation variable on the other side"
                    )
                right_val = right_raw
            # Status strings are plain strings; only ==/!= can reach here.
            result = left_val == right_val if op == "==" else left_val != right_val
            if trace is not None:
                trace.setdefault("comparisons", []).append(
                    {
                        "op": op,
                        "left": left_raw,
                        "right": right_raw,
                        "left_value": left_val,
                        "right_value": right_val,
                        "result": bool(result),
                    }
                )
            return bool(result)
        if _contains_attestation_ref(left_raw) or _contains_attestation_ref(right_raw):
            raise ValueError(
                "attestation references are only allowed as direct ==/!= operands; "
                "arithmetic, ordering and computed operands are not allowed"
            )

        # 特判字符串比较（例如 contract.status）
        if isinstance(left_raw, dict) and "var" in left_raw and str(left_raw["var"]).startswith("contract.status:"):
            left_val = _eval_contract_status(str(left_raw["var"]), trace)
            right_val = right_raw
        elif isinstance(right_raw, dict) and "var" in right_raw and str(right_raw["var"]).startswith("contract.status:"):
            right_val = _eval_contract_status(str(right_raw["var"]), trace)
            left_val = left_raw
        else:
            left_val = _eval_value(left_raw, trace)
            right_val = _eval_value(right_raw, trace)

        left = left_val
        right = right_val
        if op == "==":
            result = left == right
        elif op == "!=":
            result = left != right
        elif op == ">":
            result = left > right
        elif op == ">=":
            result = left >= right
        elif op == "<":
            result = left < right
        else:
            result = left <= right
        if trace is not None:
            trace.setdefault("comparisons", []).append(
                {
                    "op": op,
                    "left": left_raw,
                    "right": right_raw,
                    "left_value": left_val,
                    "right_value": right_val,
                    "result": bool(result),
                }
            )
        return result

    raise ValueError("unsupported op")


def _eval_contract_status(var: str, trace: Dict[str, Any] | None = None) -> str:
    # var 形如 "contract.status:<contract_id>"
    if ":" not in var:
        raise ValueError("invalid contract.status var")
    _, rest = var.split(":", 1)
    if ":" not in rest:
        contract_id = rest
    else:
        # 允许错误多写，截断为第一个 ':' 之前
        contract_id = rest.split(":", 1)[0]

    contract = get_contract(contract_id)
    if contract is None:
        raise ValueError("contract not found")
    status = str(contract.status)
    _trace_read(trace, var, status)
    return status


def _eval_value(v: Any, trace: Dict[str, Any] | None = None) -> float:
    if isinstance(v, (int, float)):
        return float(v)

    if isinstance(v, dict):
        # 变量引用
        if "var" in v:
            return float(resolve_var(str(v["var"]), trace))

        op = v.get("op")
        if op == "var":
            args = v.get("args")
            if isinstance(args, str):
                return float(resolve_var(args, trace))
            if isinstance(args, list) and len(args) == 1 and isinstance(args[0], str):
                return float(resolve_var(args[0], trace))
            if isinstance(args, dict) and "var" in args:
                return float(resolve_var(str(args["var"]), trace))
            raise ValueError("invalid value")
        if op in {"add", "sub", "mul", "div", "min", "max"}:
            args = v.get("args")
            if not isinstance(args, list) or not args:
                raise ValueError("invalid args for op")
            vals = [_eval_value(a, trace) for a in args]

            if op == "add":
                return float(sum(vals))
            if op == "sub":
                if len(vals) != 2:
                    raise ValueError("sub requires exactly 2 args")
                return float(vals[0] - vals[1])
            if op == "mul":
                res = 1.0
                for x in vals:
                    res *= x
                return float(res)
            if op == "div":
                if len(vals) != 2:
                    raise ValueError("div requires exactly 2 args")
                if vals[1] == 0:
                    raise ValueError("division by zero")
                return float(vals[0] / vals[1])
            if op == "min":
                return float(min(vals))
            if op == "max":
                return float(max(vals))

    raise ValueError("invalid value")


def should_run(
    schedule: Dict[str, Any],
    state: Dict[str, Any],
    *,
    now: datetime | str | None = None,
    activated_at: datetime | str | None = None,
) -> bool:
    """Return True if schedule allows this rule run now.

    schedule:
    - {"type": "once"}
    - {"type": "interval", "interval_seconds": 60, "max_runs": 10}

    state:
    - {"runs": 0, "last_run_at": "..."}
    """

    stype = str(schedule.get("type") or "once")

    runs = int(state.get("runs") or 0)

    # 系统硬限制：任何规则最多执行 MAX_RULE_RUNS_HARD_LIMIT 次
    if runs >= MAX_RULE_RUNS_HARD_LIMIT:
        return False

    max_runs = schedule.get("max_runs")

    if stype == "interval" and max_runs is None:
        raise ValueError("max_runs required for interval schedule")

    if max_runs is not None:
        max_runs_i = int(max_runs)
        if max_runs_i < 1:
            raise ValueError("invalid max_runs")
        if max_runs_i > MAX_RULE_RUNS_HARD_LIMIT:
            raise ValueError("max_runs exceeds hard limit")
        if runs >= max_runs_i:
            return False

    if stype == "once":
        return runs == 0

    if stype == "interval":
        interval = int(schedule.get("interval_seconds") or 0)
        if interval <= 0:
            raise ValueError("invalid interval_seconds")

        last = state.get("last_run_at")
        first_run_policy = str(schedule.get("first_run") or "immediate").strip().lower()
        if first_run_policy not in {"immediate", "after_interval"}:
            raise ValueError("invalid first_run policy")

        if not last:
            if first_run_policy == "after_interval":
                if activated_at is None:
                    return False
                baseline = parse_time_utc(activated_at, name="activated_at")
                now_dt = parse_time_utc(now, name="now") if now is not None else economic_now()
                return (now_dt - baseline).total_seconds() >= interval
            return True

        last_dt = parse_time_utc(last, name="rule last_run_at")
        now_dt = parse_time_utc(now, name="now") if now is not None else economic_now()
        return (now_dt - last_dt).total_seconds() >= interval

    raise ValueError("unsupported schedule type")


def parse_transfers(
    raw: Any, traces: List[Dict[str, Any]] | None = None
) -> List[ContractTransfer]:
    if not isinstance(raw, list) or not raw:
        raise ValueError("transfers must be list")

    transfers: List[ContractTransfer] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError("invalid transfer")

        q_raw = item.get("quantity")
        if isinstance(q_raw, dict) and "expr" in q_raw:
            item_trace: Dict[str, Any] = {}
            qty = _eval_value(q_raw.get("expr"), item_trace)
        else:
            qty = float(q_raw)
            item_trace = {}
        if traces is not None:
            traces.append(
                {
                    "index": idx,
                    "quantity": float(qty),
                    "reads": item_trace.get("reads", []),
                }
            )

        transfers.append(
            ContractTransfer(
                from_account_id=str(item.get("from")).lower(),
                to_account_id=str(item.get("to")).lower(),
                asset_type=str(item.get("asset_type")).upper(),
                symbol=str(item.get("symbol")),
                quantity=float(qty),
            )
        )
    return transfers
