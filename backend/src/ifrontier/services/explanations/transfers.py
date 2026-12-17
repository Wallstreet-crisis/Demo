from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any, Dict, List, Optional, Sequence, Tuple
from .sources import (
    _EPS,
    _finite,
    _fmt,
    _norm,
    _unit_for,
)
from .ledger import (
    _DEFAULT_REASON_LABELS,
)


def _default_evidence_view(
    transfer_evidence: Any,
    *,
    fill_ratio: Optional[float],
    defaulted_event: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Summarise why a default/scaling happened from recorded availability.

    Only ``transfer_evidence`` is used for the reason; old events return
    ``present=False`` and the caller keeps the ``default_reason_not_recorded``
    unknown instead of guessing from current balances.
    """

    present = isinstance(transfer_evidence, dict)
    default_occurred = bool(fill_ratio is not None and fill_ratio < 1.0 - _EPS)
    out: Dict[str, Any] = {
        "present": present,
        "source": "transfer_evidence.availability" if present else "not_recorded",
        "default_occurred": default_occurred,
        "fill_ratio": fill_ratio,
        "min_fill_ratio": None,
        "raw_global_ratio": None,
        "global_ratio": None,
        "right_indivisible": None,
        "reasons": [],
        "reason_codes": [],
        "reason_labels": [],
        "policy_causes": [],
        "policy_cause_labels": [],
        "shortfall_by_from": {},
        "summary": "",
        "note": "",
    }
    te = transfer_evidence if isinstance(transfer_evidence, dict) else {}
    if present:
        min_fill = _finite(te.get("min_fill_ratio"))
        raw_ratio = _finite(te.get("raw_global_ratio"))
        global_ratio = _finite(te.get("global_ratio"))
        right_ind = bool(te.get("right_indivisible"))
        out.update(
            {
                "min_fill_ratio": min_fill,
                "raw_global_ratio": raw_ratio,
                "global_ratio": global_ratio,
                "right_indivisible": right_ind,
            }
        )
        reasons: List[Dict[str, Any]] = []
        raw_avail = te.get("availability")
        if isinstance(raw_avail, list):
            for item in raw_avail:
                if not isinstance(item, dict):
                    continue
                code = str(item.get("reason") or "")
                reasons.append(
                    {
                        "from": _norm(item.get("from")),
                        "asset_type": str(item.get("asset_type") or "").upper(),
                        "symbol": str(item.get("symbol")),
                        "required": _finite(item.get("required")),
                        "available": _finite(item.get("available")),
                        "ratio": _finite(item.get("ratio")),
                        "reason": code,
                        "label": _DEFAULT_REASON_LABELS.get(code, code),
                    }
                )
        out["reasons"] = reasons
        non_ok = [item for item in reasons if item["reason"] and item["reason"] != "ok"]
        codes = sorted({item["reason"] for item in non_ok})
        out["reason_codes"] = codes
        out["reason_labels"] = [_DEFAULT_REASON_LABELS.get(code, code) for code in codes]
        policy_causes: List[str] = []
        if min_fill is not None and raw_ratio is not None and raw_ratio < min_fill - _EPS:
            policy_causes.append("min_fill_ratio")
        if right_ind and raw_ratio is not None and raw_ratio < 1.0 - _EPS:
            policy_causes.append("right_indivisible")
        out["policy_causes"] = policy_causes
        out["policy_cause_labels"] = [
            "最低履行比例 min_fill_ratio"
            if cause == "min_fill_ratio"
            else "含不可分权利，整组原子处理（right_indivisible）"
            for cause in policy_causes
        ]
        shortfalls = te.get("shortfall_by_from")
        if not isinstance(shortfalls, dict) and defaulted_event is not None:
            shortfalls = (defaulted_event.get("payload") or {}).get("shortfall_by_from")
        out["shortfall_by_from"] = shortfalls if isinstance(shortfalls, dict) else {}
        if default_occurred:
            parts: List[str] = []
            if non_ok:
                parts.append(
                    "违约原因（执行记录）："
                    + "；".join(
                        f"{item['label']}（{item['reason']}；{item['from']} 需 {_fmt(item['required'])}、"
                        f"可用 {_fmt(item['available'])}）"
                        for item in non_ok
                    )
                )
            if policy_causes:
                parts.append("策略原因：" + "；".join(out["policy_cause_labels"]))
            if not non_ok and not policy_causes:
                parts.append("执行记录中的可用量原因均为 ok，且未见策略原因；需检查证据完整")
            parts.append(f"fill_ratio={_fmt(fill_ratio)}")
            out["summary"] = "。".join(parts) + "。"
        elif non_ok:
            out["summary"] = "可用量记录含非 ok 原因，但本次未发生默认缩放。"
        else:
            out["summary"] = "执行记录未显示违约原因（未发生默认缩放，可用量记录均为 ok 或为空）。"
        out["note"] = (
            "原因来自 transfer_evidence.availability / min_fill_ratio / raw_global_ratio / "
            "right_indivisible，是执行时的可用量记录，不是当前余额。"
        )
    else:
        if defaulted_event is not None or default_occurred:
            out["note"] = (
                "旧事件缺少 transfer_evidence；违约原因（资金不足/权利不可用等）不可考，"
                "只能记录 CONTRACT_DEFAULTED 的 fill_ratio 与 shortfall_by_from。"
            )
        else:
            out["note"] = "事件缺少 transfer_evidence；无违约原因可报告。"
    return out


def _canonical_leg_tuple(item: Dict[str, Any]) -> Tuple[str, str, str, str, float]:
    quantity = _finite(item.get("quantity"))
    return (
        _norm(item.get("from")),
        _norm(item.get("to")),
        str(item.get("asset_type") or "").upper(),
        str(item.get("symbol") or ""),
        round(float(quantity) if quantity is not None else 0.0, 9),
    )


def _reconcile_scaled_legs(
    transfer_evidence: Any,
    actual_legs: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    if not isinstance(transfer_evidence, dict) or not isinstance(
        transfer_evidence.get("scaled_legs"), list
    ):
        return {
            "available": False,
            "matches": None,
            "scaled_legs": [],
            "ledger_legs": [],
            "unmatched_scaled": [],
            "unmatched_ledger": [],
            "note": "事件缺少 transfer_evidence.scaled_legs；无法核对缩放后腿与账本分录。",
        }
    scaled = [
        {
            "from": _norm(item.get("from")),
            "to": _norm(item.get("to")),
            "asset_type": str(item.get("asset_type") or "").upper(),
            "symbol": str(item.get("symbol") or ""),
            "quantity": _finite(item.get("quantity")) or 0.0,
            "unit": _unit_for(item.get("asset_type") or ""),
        }
        for item in transfer_evidence.get("scaled_legs") or []
        if isinstance(item, dict)
    ]
    ledger = [
        {
            "from": leg["from"],
            "to": leg["to"],
            "asset_type": leg["asset_type"],
            "symbol": leg["symbol"],
            "quantity": leg["quantity"],
            "unit": leg["unit"],
        }
        for leg in actual_legs
    ]
    scaled_counter = Counter(_canonical_leg_tuple(item) for item in scaled)
    ledger_counter = Counter(_canonical_leg_tuple(item) for item in ledger)
    unmatched_scaled = []
    for item in scaled:
        key = _canonical_leg_tuple(item)
        if scaled_counter[key] > ledger_counter.get(key, 0):
            unmatched_scaled.append(item)
            scaled_counter[key] -= 1
    # Recompute counters for a clean comparison; simpler: compare multisets.
    scaled_counter = Counter(_canonical_leg_tuple(item) for item in scaled)
    ledger_counter = Counter(_canonical_leg_tuple(item) for item in ledger)
    unmatched_scaled = []
    for item in scaled:
        key = _canonical_leg_tuple(item)
        if scaled_counter[key] > 0 and ledger_counter.get(key, 0) > 0:
            scaled_counter[key] -= 1
            ledger_counter[key] -= 1
        else:
            unmatched_scaled.append(item)
    unmatched_ledger = []
    # Rebuild ledger counter once more against scaled to list unmatched ledger legs.
    scaled_remaining = Counter(_canonical_leg_tuple(item) for item in scaled)
    for item in ledger:
        key = _canonical_leg_tuple(item)
        if scaled_remaining.get(key, 0) > 0:
            scaled_remaining[key] -= 1
        else:
            unmatched_ledger.append(item)
    matches = not unmatched_scaled and not unmatched_ledger
    return {
        "available": True,
        "matches": bool(matches),
        "scaled_legs": scaled,
        "ledger_legs": ledger,
        "unmatched_scaled": unmatched_scaled,
        "unmatched_ledger": unmatched_ledger,
        "note": (
            "scaled_legs 是引擎在 apply_contract_transfers 前记录的缩放后腿；"
            "ledger_legs 是已提交分录按同额借贷配对得到的实际腿；"
            "两者应逐腿一致，实付金额仍以已提交账本为准。"
        ),
    }


def _formula_from_transfer_evidence(
    *,
    specs: Sequence[Dict[str, Any]],
    transfer_evidence: Dict[str, Any],
    actual_legs: Sequence[Dict[str, Any]],
    defaulted_event: Optional[Dict[str, Any]],
    fill_ratio: Optional[float],
    fill_ratio_source: Optional[str],
) -> Optional[Dict[str, Any]]:
    """Build the formula obligation from the execution's own recorded reads.

    ``quantity_reads[].quantity`` is the pre-scaling formula amount;
    ``availability[].required`` is the same obligation grouped by payer/asset;
    ``scaled_legs`` is the post-scaling amount the engine attempted to post.
    The ledger actual remains the separate proof of committed payment.
    """

    if not isinstance(transfer_evidence, dict):
        return None
    quantity_reads_raw = transfer_evidence.get("quantity_reads")
    if not isinstance(quantity_reads_raw, list):
        return None
    availability_raw = transfer_evidence.get("availability")
    availability: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    if isinstance(availability_raw, list):
        for item in availability_raw:
            if not isinstance(item, dict):
                continue
            group = (
                _norm(item.get("from")),
                str(item.get("asset_type") or "").upper(),
                str(item.get("symbol") or ""),
            )
            availability[group] = item
    reads_by_index: Dict[int, List[Dict[str, Any]]] = {}
    qty_by_index: Dict[int, Optional[float]] = {}
    for item in quantity_reads_raw:
        if not isinstance(item, dict):
            continue
        index = item.get("index")
        if not isinstance(index, int) or isinstance(index, bool):
            continue
        qty_by_index[index] = _finite(item.get("quantity"))
        reads_by_index[index] = [
            {"ref": str(reading.get("ref")), "value": reading.get("value")}
            for reading in (item.get("reads") or [])
            if isinstance(reading, dict) and reading.get("ref") is not None
        ]
    actual_groups: Dict[Tuple[str, str, str], float] = defaultdict(float)
    for leg in actual_legs:
        actual_groups[(leg["from"], leg["asset_type"], leg["symbol"])] += float(leg["quantity"])
    shortfalls: Dict[Tuple[str, str, str], float] = {}
    raw_short = transfer_evidence.get("shortfall_by_from")
    if not isinstance(raw_short, dict) and defaulted_event is not None:
        raw_short = (defaulted_event.get("payload") or {}).get("shortfall_by_from")
    if isinstance(raw_short, dict):
        for from_id, items in raw_short.items():
            if not isinstance(items, dict):
                continue
            for key, value in items.items():
                key_text = str(key)
                if ":" not in key_text:
                    continue
                asset, symbol = key_text.split(":", 1)
                amount = _finite(value)
                if amount is not None:
                    shortfalls[(_norm(from_id), asset.upper(), symbol)] = amount
    specs_list = list(specs or [])
    groups: set = set(availability) | set(actual_groups) | set(shortfalls)
    leg_rows: List[Dict[str, Any]] = []
    group_known_sum: Dict[Tuple[str, str, str], float] = defaultdict(float)
    group_unknown_count: Dict[Tuple[str, str, str], int] = defaultdict(int)
    spec_groups: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = defaultdict(list)
    for spec in specs_list:
        if spec.get("from") and spec.get("asset_type") and spec.get("symbol") is not None:
            group = (spec["from"], spec["asset_type"], spec["symbol"])
            spec_groups[group].append(spec)
            groups.add(group)
    conflict = False
    if specs_list:
        for spec in specs_list:
            index = spec.get("index")
            group = (
                (spec.get("from"), spec.get("asset_type"), spec.get("symbol"))
                if spec.get("from") and spec.get("asset_type") and spec.get("symbol") is not None
                else None
            )
            static_q = (
                spec.get("quantity")
                if spec.get("quantity_kind") in {"literal", "static_expression"}
                and spec.get("quantity") is not None
                else None
            )
            fq: Optional[float] = None
            fstatus = "unknown"
            basis: Optional[str] = None
            reads: List[Dict[str, Any]] = []
            if index in qty_by_index and qty_by_index[index] is not None:
                fq = float(qty_by_index[index])
                fstatus = "recorded"
                basis = "transfer_evidence.quantity_reads (evaluated at execution)"
                reads = reads_by_index.get(index, [])
            elif static_q is not None:
                fq = float(static_q)
                fstatus = "known_from_terms"
                basis = "static clause quantity (transfer evidence entry missing)"
            row = {
                "index": index,
                "from": spec.get("from"),
                "to": spec.get("to"),
                "asset_type": spec.get("asset_type"),
                "symbol": spec.get("symbol"),
                "unit": _unit_for(spec.get("asset_type") or ""),
                "listed_quantity": static_q,
                "listed_quantity_kind": spec.get("quantity_kind"),
                "formula_quantity": fq,
                "formula_status": fstatus,
                "basis": basis,
                "group": list(group) if group else None,
                "group_formula_total": None,
                "reads": reads,
            }
            leg_rows.append(row)
            if group is not None:
                if fq is not None:
                    group_known_sum[group] += fq
                else:
                    group_unknown_count[group] += 1
    group_qty: Dict[Tuple[str, str, str], Optional[float]] = {}
    group_basis: Dict[Tuple[str, str, str], Optional[str]] = {}
    for group in sorted(groups):
        avail = availability.get(group)
        required = _finite(avail.get("required")) if isinstance(avail, dict) else None
        if required is not None:
            qty = required
            basis = "transfer_evidence.availability.required"
            if (
                group in spec_groups
                and group_unknown_count.get(group, 0) == 0
                and abs(group_known_sum.get(group, 0.0) - required)
                > max(1e-6, abs(required) * 1e-6)
            ):
                conflict = True
                basis += "; conflict_with_sum_of_quantity_reads"
        elif group in spec_groups and group_unknown_count.get(group, 0) == 0:
            qty = float(group_known_sum.get(group, 0.0))
            basis = "sum of transfer_evidence.quantity_reads"
        elif group in actual_groups and fill_ratio is not None and fill_ratio > _EPS:
            qty = float(actual_groups[group]) / float(fill_ratio)
            basis = "actual_ledger_quantity / fill_ratio (availability entry missing)"
        else:
            qty = None
            basis = "formula quantity not recorded for this group"
        group_qty[group] = qty
        group_basis[group] = basis

    # Assign group totals / derive a single missing leg where possible.
    if specs_list:
        for row in leg_rows:
            group = tuple(row["group"]) if row.get("group") else None
            if group is None:
                continue
            row["group_formula_total"] = group_qty.get(group)
            if row["formula_status"] == "unknown" and group_qty.get(group) is not None:
                if group_unknown_count.get(group, 0) == 1:
                    row["formula_quantity"] = max(
                        0.0, float(group_qty[group]) - float(group_known_sum.get(group, 0.0))
                    )
                    row["formula_status"] = "derived_from_group_total"
                    row["basis"] = "group required minus other recorded formula legs"
    else:
        # Terms unavailable: groups still come from availability; when full fill
        # is recorded, scaled_legs == formula legs, otherwise only group totals.
        if fill_ratio is not None and fill_ratio >= 1.0 - _EPS:
            scaled_raw = transfer_evidence.get("scaled_legs")
            if isinstance(scaled_raw, list):
                for item in scaled_raw:
                    if not isinstance(item, dict):
                        continue
                    quantity = _finite(item.get("quantity"))
                    if quantity is None:
                        continue
                    group = (
                        _norm(item.get("from")),
                        str(item.get("asset_type") or "").upper(),
                        str(item.get("symbol") or ""),
                    )
                    leg_rows.append(
                        {
                            "index": None,
                            "from": group[0],
                            "to": _norm(item.get("to")),
                            "asset_type": group[1],
                            "symbol": group[2],
                            "unit": _unit_for(group[1]),
                            "listed_quantity": None,
                            "listed_quantity_kind": None,
                            "formula_quantity": float(quantity),
                            "formula_status": "recorded_from_scaled_legs_full_fill",
                            "basis": "full fill: scaled_legs equals formula legs; legs attributed from scaled_legs",
                            "group": list(group),
                            "group_formula_total": group_qty.get(group),
                            "reads": [],
                        }
                    )

    # by_group and shortfall vs actual.
    all_groups_known = all(group_qty.get(group) is not None for group in groups)
    by_group: List[Dict[str, Any]] = []
    diffs: List[Dict[str, Any]] = []
    asset_diffs: Dict[str, float] = defaultdict(float)
    by_asset: Dict[str, float] = defaultdict(float)
    for group in sorted(groups):
        qty = group_qty.get(group)
        actual = actual_groups.get(group, 0.0)
        short_event = shortfalls.get(group)
        group_consistent = qty is not None
        if qty is not None:
            key = group[1] if group[1] == "CASH" else f"{group[1]}:{group[2]}"
            by_asset[key] += float(qty)
            if short_event is not None:
                expected_short = max(0.0, float(qty) - actual)
                if abs(short_event - expected_short) > max(1e-6, abs(float(qty)) * 1e-6):
                    group_consistent = False
                    conflict = True
            diff = float(qty) - actual
            if abs(diff) > 1e-6:
                diffs.append(
                    {
                        "from": group[0],
                        "asset_type": group[1],
                        "symbol": group[2],
                        "quantity": diff,
                        "unit": _unit_for(group[1]),
                        "basis": "formula_minus_actual",
                    }
                )
                asset_diffs[key] += diff
        by_group.append(
            {
                "from": group[0],
                "asset_type": group[1],
                "symbol": group[2],
                "quantity": qty,
                "actual": actual,
                "shortfall_event": short_event,
                "basis": group_basis.get(group),
                "consistent": group_consistent,
                "unit": _unit_for(group[1]),
            }
        )
    if all_groups_known:
        status = "conflict" if conflict else "known"
    elif any(qty is not None for qty in group_qty.values()):
        status = "conflict" if conflict else "partial"
    else:
        status = "conflict" if conflict else "unknown"
    formula_cash_total = (
        sum(float(v) for group, v in group_qty.items() if group[1] == "CASH" and v is not None)
        if all_groups_known
        else None
    )
    shortfall_vs_actual = None
    if all_groups_known:
        shortfall_vs_actual = {
            "by_group": diffs,
            "cash_total": sum(float(d["quantity"]) for d in diffs if d["asset_type"] == "CASH"),
            "quantity_total_by_asset": dict(sorted(asset_diffs.items())),
            "source": "formula_groups_minus_actual_legs",
        }
    shortfall_event = None
    if shortfalls:
        shortfall_event = {
            "by_group": [
                {
                    "from": group[0],
                    "asset_type": group[1],
                    "symbol": group[2],
                    "quantity": qty,
                    "unit": _unit_for(group[1]),
                }
                for group, qty in sorted(shortfalls.items())
            ],
            "cash_total": sum(qty for group, qty in shortfalls.items() if group[1] == "CASH"),
            "source": "transfer_evidence.shortfall_by_from",
        }
    if fill_ratio is not None and fill_ratio < 1.0 - _EPS:
        fill_state = "partial_or_default_scaled"
    elif defaulted_event is not None:
        fill_state = "defaulted"
    else:
        fill_state = "full"
    notes = [
        "公式应付来自执行记录的 transfer_evidence.quantity_reads 与 availability.required；"
        "未用当前余额或条款重算公式金额。",
        "scaled_legs 为缩放后实付腿；实际已提交付款仍以账本分录为准（见 transfer_evidence.scaled_ledger）。",
    ]
    if conflict:
        notes.append("transfer_evidence 内部记录不一致（quantity_reads/availability/shortfall）；已标 conflict。")
    leg_rows.sort(key=lambda row: (row.get("index") if row.get("index") is not None else 10**9, row.get("from") or ""))
    return {
        "status": status,
        "source": "transfer_evidence",
        "terms_assisted": bool(specs_list),
        "fill_state": fill_state,
        "cash_total": formula_cash_total,
        "by_asset": dict(sorted(by_asset.items())) if all_groups_known else {},
        "by_group": by_group,
        "legs": leg_rows,
        "shortfall_vs_actual": shortfall_vs_actual,
        "shortfall_event": shortfall_event,
        "fill_ratio": fill_ratio,
        "fill_ratio_source": fill_ratio_source,
        "notes": notes,
    }


def _formula_evidence_coverage(
    specs: Sequence[Dict[str, Any]],
    transfer_evidence: Any,
) -> Tuple[List[str], Dict[int, Dict[str, Any]]]:
    """Return (missing refs, per-spec recorded read map) for formula reads."""

    reads_by_index: Dict[int, List[Dict[str, Any]]] = {}
    if isinstance(transfer_evidence, dict) and isinstance(
        transfer_evidence.get("quantity_reads"), list
    ):
        for item in transfer_evidence.get("quantity_reads") or []:
            if not isinstance(item, dict):
                continue
            index = item.get("index")
            if not isinstance(index, int) or isinstance(index, bool):
                continue
            reads_by_index[index] = [
                {"ref": str(r.get("ref")), "value": r.get("value")}
                for r in (item.get("reads") or [])
                if isinstance(r, dict) and r.get("ref") is not None
            ]
    missing: List[str] = []
    per_spec: Dict[int, Dict[str, Any]] = {}
    for spec in specs:
        index = spec.get("index")
        refs = list(spec.get("refs") or [])
        recorded = reads_by_index.get(index)
        recorded_refs = {str(r["ref"]) for r in recorded} if recorded is not None else set()
        spec_missing = [ref for ref in refs if ref not in recorded_refs]
        missing.extend(spec_missing)
        per_spec[index if isinstance(index, int) else -1] = {
            "recorded": recorded is not None,
            "reads": recorded or [],
            "missing": sorted(set(spec_missing)),
        }
    return sorted(set(missing)), per_spec
