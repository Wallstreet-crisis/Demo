from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, List, Optional, Sequence, Tuple
from .sources import (
    _EPS,
    _finite,
    _norm,
    _unit_for,
)
from .conditions import (
    _static_value,
)


def _extract_transfer_specs(container: Any) -> List[Dict[str, Any]]:
    raw: Any = None
    if isinstance(container, dict):
        if "actions" in container and isinstance(container.get("actions"), dict):
            raw = container["actions"].get("transfers")
        elif "transfers" in container:
            raw = container.get("transfers")
    if not isinstance(raw, list):
        return []
    specs: List[Dict[str, Any]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            specs.append(
                {
                    "index": index,
                    "valid": False,
                    "from": None,
                    "to": None,
                    "asset_type": None,
                    "symbol": None,
                    "quantity_kind": "invalid",
                    "quantity": None,
                    "expression": None,
                    "refs": None,
                }
            )
            continue
        q_raw = item.get("quantity")
        static_value: Optional[float] = None
        refs: Optional[List[str]] = None
        expression: Any = None
        kind = "invalid"
        if isinstance(q_raw, dict) and "expr" in q_raw:
            expression = q_raw.get("expr")
            static_value, refs = _static_value(expression)
            if static_value is not None and refs == []:
                kind = "static_expression"
            elif refs:
                kind = "expression"
            else:
                kind = "invalid_expression"
        elif isinstance(q_raw, (int, float)) and not isinstance(q_raw, bool):
            static_value = _finite(q_raw)
            kind = "literal" if static_value is not None else "invalid"
        else:
            kind = "invalid"
        specs.append(
            {
                "index": index,
                "valid": kind != "invalid" and kind != "invalid_expression",
                "from": _norm(item.get("from")) or None,
                "to": _norm(item.get("to")) or None,
                "asset_type": str(item.get("asset_type") or "").upper() or None,
                "symbol": str(item.get("symbol")) if item.get("symbol") is not None else None,
                "quantity_kind": kind,
                "quantity": static_value,
                "expression": expression,
                "refs": refs,
            }
        )
    return specs


def _ledger_legs(entries: Sequence[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Pair negative/positive ledger entries into transfer legs, preserving duplicates."""

    grouped: Dict[Tuple[str, str, float], Dict[str, List[Dict[str, Any]]]] = {}
    for entry in entries:
        delta = entry.get("delta")
        if delta is None or abs(delta) <= _EPS:
            continue
        key = (str(entry["asset_type"]), str(entry["symbol"]), abs(float(delta)))
        bucket = grouped.setdefault(key, {"neg": [], "pos": []})
        if delta < 0:
            bucket["neg"].append(entry)
        else:
            bucket["pos"].append(entry)
    legs: List[Dict[str, Any]] = []
    unpaired: List[Dict[str, Any]] = []
    for (asset_type, symbol, qty), bucket in grouped.items():
        negs = sorted(bucket["neg"], key=lambda e: e["ledger_order"])
        poss = sorted(bucket["pos"], key=lambda e: e["ledger_order"])
        pair_count = min(len(negs), len(poss))
        for idx in range(pair_count):
            neg = negs[idx]
            pos = poss[idx]
            legs.append(
                {
                    "from": neg["account_id"],
                    "to": pos["account_id"],
                    "asset_type": asset_type,
                    "symbol": symbol,
                    "quantity": float(qty),
                    "unit": _unit_for(asset_type),
                    "ledger_entry_ids": [neg["entry_id"], pos["entry_id"]],
                    "from_entry_id": neg["entry_id"],
                    "to_entry_id": pos["entry_id"],
                    "from_ledger_order": neg["ledger_order"],
                    "to_ledger_order": pos["ledger_order"],
                    "recorded_at": neg.get("recorded_at"),
                }
            )
        for entry in negs[pair_count:]:
            unpaired.append(
                {
                    "entry_id": entry["entry_id"],
                    "account_id": entry["account_id"],
                    "delta": entry["delta"],
                    "reason": "no matching receiving leg with the same asset/symbol/quantity",
                }
            )
        for entry in poss[pair_count:]:
            unpaired.append(
                {
                    "entry_id": entry["entry_id"],
                    "account_id": entry["account_id"],
                    "delta": entry["delta"],
                    "reason": "no matching paying leg with the same asset/symbol/quantity",
                }
            )
    legs.sort(key=lambda leg: (leg["from_ledger_order"], leg["to_ledger_order"]))
    unpaired.sort(key=lambda item: item["entry_id"])
    return legs, unpaired


def _actual_legs_summary(legs: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    cash_arrived: Dict[str, float] = defaultdict(float)
    cash_paid: Dict[str, float] = defaultdict(float)
    by_asset: Dict[str, float] = defaultdict(float)
    for leg in legs:
        asset = leg["asset_type"]
        by_asset[asset] += float(leg["quantity"])
        if asset == "CASH":
            cash_arrived[leg["to"]] += float(leg["quantity"])
            cash_paid[leg["from"]] += float(leg["quantity"])
    return {
        "cash_arrived_by": {k: v for k, v in sorted(cash_arrived.items())},
        "cash_paid_by": {k: v for k, v in sorted(cash_paid.items())},
        "by_asset_type": {k: v for k, v in sorted(by_asset.items())},
    }


def _ledger_entries_view(entries: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [
        {
            "entry_id": entry["entry_id"],
            "account_id": entry["account_id"],
            "asset_type": entry["asset_type"],
            "symbol": entry["symbol"],
            "delta": entry["delta"],
            "unit": _unit_for(entry["asset_type"]),
            "event_id": entry["event_id"],
            "ledger_order": entry["ledger_order"],
            "recorded_at": entry.get("recorded_at"),
        }
        for entry in entries
    ]


def _shortfall_groups(defaulted_event: Optional[Dict[str, Any]]) -> Tuple[Optional[Dict[Tuple[str, str, str], float]], Optional[float]]:
    """Return (formula shortfall by (from, asset, symbol), fill_ratio)."""

    if defaulted_event is None:
        return None, None
    payload = defaulted_event.get("payload") or {}
    fill = _finite(payload.get("fill_ratio"))
    raw = payload.get("shortfall_by_from")
    groups: Dict[Tuple[str, str, str], float] = {}
    if isinstance(raw, dict):
        for from_id, items in raw.items():
            if not isinstance(items, dict):
                continue
            for key, value in items.items():
                amount = _finite(value)
                if amount is None:
                    continue
                key_text = str(key)
                if ":" not in key_text:
                    continue
                asset, symbol = key_text.split(":", 1)
                groups[(_norm(from_id), asset.upper(), symbol)] = amount
    return groups, fill


def _group_label(group: Tuple[str, str, str]) -> str:
    return f"{group[0]} / {group[1]} {group[2]}"


def _compute_formula(
    specs: Sequence[Dict[str, Any]],
    *,
    actual_legs: Sequence[Dict[str, Any]],
    actual_entries: Sequence[Dict[str, Any]],
    executed: bool,
    defaulted_event: Optional[Dict[str, Any]],
    settlement_event_id: Optional[str],
    fill_ratio: Optional[float],
    fill_ratio_source: Optional[str],
) -> Dict[str, Any]:
    """Recover formula obligations from execution evidence only.

    * full fill: amounts equal the actually paid legs (a positive formula leg
      cannot disappear without a default);
    * defaulted: ``shortfall_by_from`` is the engine's own record of
      ``required - required * fill_ratio``, so ``required`` is recoverable;
    * the scaling is uniform (``quantity * fill_ratio``), so a paid leg with
      ``fill_ratio > 0`` also implies ``formula = paid / fill_ratio``.

    The exact historical *variable read value* remains unknown; these
    identities only recover the resulting amount.
    """

    notes: List[str] = []
    spec_groups: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = defaultdict(list)
    for spec in specs:
        if spec.get("from") and spec.get("asset_type") and spec.get("symbol") is not None:
            spec_groups[(spec["from"], spec["asset_type"], spec["symbol"])].append(spec)
    actual_groups: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = defaultdict(list)
    for leg in actual_legs:
        actual_groups[(leg["from"], leg["asset_type"], leg["symbol"])].append(leg)
    actual_totals = {group: sum(float(l["quantity"]) for l in legs) for group, legs in actual_groups.items()}

    all_groups = sorted(set(spec_groups) | set(actual_groups))
    shortfall_groups, _default_fill = _shortfall_groups(defaulted_event)

    if not executed:
        return {
            "status": "not_incurred",
            "source": "rule_not_executed",
            "cash_total": None,
            "by_asset": {},
            "by_group": [],
            "legs": [],
            "shortfall_vs_actual": None,
            "shortfall_source": None,
            "fill_ratio": fill_ratio,
            "fill_ratio_source": fill_ratio_source,
            "notes": ["规则未执行，公式义务未发生；不把条款金额当作已成立应付。"],
        }

    group_results: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    conflict = False
    if fill_ratio is None:
        status = "unknown"
        notes.append("缺少可证明的默认缩放比例（fill_ratio），无法由执行路径恢复公式应付。")
        formula_total_known = False
    elif fill_ratio >= 1.0 - _EPS:
        status = "known"
        if defaulted_event is not None:
            notes.append("事件记录 fill_ratio≈1 且存在违约事件，证据不一致；按执行路径仅能报告实付。")
            status = "conflict"
            conflict = True
        for group in all_groups:
            total = actual_totals.get(group, 0.0)
            if group in actual_groups:
                basis = "full_fill_actual_equals_formula"
            else:
                basis = "full_fill_absent_paid_leg_implies_zero_within_epsilon"
                if group in spec_groups:
                    static_values = [
                        s["quantity"]
                        for s in spec_groups[group]
                        if s.get("quantity_kind") == "literal" or s.get("quantity_kind") == "static_expression"
                    ]
                    if static_values and any(v > _EPS for v in static_values if v is not None):
                        conflict = True
                        status = "conflict"
                        basis = "conflict_full_fill_positive_static_leg_has_no_ledger_entry"
                        notes.append(
                            f"组 {_group_label(group)} 有正的静态应付但账本没有任何实付分录；"
                            "执行事件/账本证据不一致，不能据此断言实付为零。"
                        )
            group_results[group] = {"quantity": total, "basis": basis, "consistent": not conflict}
    else:
        # Defaulted / partial fill: recover required from shortfall_by_from.
        status = "known"
        if shortfall_groups is None:
            status = "unknown"
            notes.append("执行事件没有可解析的 CONTRACT_DEFAULTED.shortfall_by_from；公式应付未知。")
        else:
            if defaulted_event is None:
                status = "unknown"
                notes.append("未找到与此结算对应的 CONTRACT_DEFAULTED 事件。")
            for group in sorted(set(all_groups) | set(shortfall_groups)):
                short = shortfall_groups.get(group)
                actual = actual_totals.get(group, 0.0)
                if fill_ratio <= _EPS:
                    if actual > _EPS:
                        conflict = True
                        status = "conflict"
                        notes.append(
                            f"组 {_group_label(group)} 在 fill_ratio=0 时仍有实付分录；事件与账本不一致。"
                        )
                    required = short if short is not None else 0.0
                    basis = "default_shortfall_by_from_required_equals_shortfall_at_ratio_0"
                else:
                    if short is not None:
                        required = short / (1.0 - fill_ratio)
                        basis = "default_shortfall_by_from_required_shortfall_over_one_minus_fill_ratio"
                        expected_paid = required * fill_ratio
                        if abs(expected_paid - actual) > max(1e-6, abs(expected_paid) * 1e-6):
                            conflict = True
                            status = "conflict"
                            notes.append(
                                f"组 {_group_label(group)} 由缺口反推的应付 {required} 与实付 {actual} 不一致；"
                                "证据冲突。"
                            )
                    elif actual > _EPS:
                        required = actual / fill_ratio
                        basis = "default_paid_over_fill_ratio_shortfall_missing"
                    else:
                        required = 0.0
                        basis = "default_absent_from_shortfall_and_ledger_implies_zero"
                        if group in spec_groups:
                            static_values = [
                                s["quantity"]
                                for s in spec_groups[group]
                                if s.get("quantity_kind") in {"literal", "static_expression"}
                            ]
                            if any(v is not None and v > _EPS for v in static_values):
                                conflict = True
                                status = "conflict"
                                notes.append(
                                    f"组 {_group_label(group)} 有正的静态应付但既无实付也无缺口记录。"
                                )
                group_results[group] = {
                    "quantity": required,
                    "actual": actual,
                    "shortfall_event": short,
                    "basis": basis,
                    "consistent": not conflict,
                }

    # Assign formula quantities to individual legs where provable.
    legs_out: List[Dict[str, Any]] = []
    for group, group_specs in spec_groups.items():
        group_total = group_results.get(group, {}).get("quantity")
        static_sum = 0.0
        for spec in group_specs:
            if spec.get("quantity_kind") in {"literal", "static_expression"} and spec.get("quantity") is not None:
                static_sum += float(spec["quantity"])
        expression_specs = [
            s
            for s in group_specs
            if s.get("quantity_kind") not in {"literal", "static_expression"}
        ]
        remaining = None
        if group_total is not None:
            remaining = float(group_total) - static_sum
        for spec in group_specs:
            static = spec.get("quantity") if spec.get("quantity_kind") in {"literal", "static_expression"} else None
            leg_formula: Optional[float] = None
            leg_status = "unknown"
            leg_basis = None
            if static is not None:
                leg_formula = float(static)
                leg_status = "known_from_terms"
                leg_basis = "literal / state-independent expression in the selected clause snapshot"
                if group_total is not None and len(group_specs) == 1:
                    if abs(float(group_total) - float(static)) > max(1e-6, abs(float(group_total)) * 1e-6):
                        leg_status = "conflict"
                        leg_basis = (
                            f"terms quantity {static} differs from execution-path formula {group_total}"
                        )
                        conflict = True
                        status = "conflict"
                elif group_total is not None and len(group_specs) > 1 and any(
                    s.get("quantity_kind") not in {"literal", "static_expression"} for s in group_specs
                ):
                    # Static leg itself is still known; group total consistency is checked below.
                    pass
            elif group_total is not None:
                if len(expression_specs) == 1 and remaining is not None:
                    if remaining < -max(1e-6, abs(float(group_total)) * 1e-6):
                        leg_status = "conflict"
                        leg_basis = f"group formula total {group_total} minus static legs is negative"
                        conflict = True
                        status = "conflict"
                    else:
                        leg_formula = max(0.0, remaining)
                        leg_status = "derived_from_group_total"
                        leg_basis = (
                            "only expression leg in this (from, asset, symbol) group; "
                            "formula group total is proven by the execution path"
                        )
                else:
                    leg_status = "group_total_only"
                    leg_basis = (
                        "multiple expression legs share this group; only the group total is provable, "
                        "not the split between them"
                    )
            legs_out.append(
                {
                    "index": spec.get("index"),
                    "from": spec.get("from"),
                    "to": spec.get("to"),
                    "asset_type": spec.get("asset_type"),
                    "symbol": spec.get("symbol"),
                    "unit": _unit_for(spec.get("asset_type") or ""),
                    "listed_quantity": static,
                    "listed_quantity_kind": spec.get("quantity_kind"),
                    "formula_quantity": leg_formula,
                    "formula_status": leg_status,
                    "basis": leg_basis,
                    "group": list(group),
                    "group_formula_total": group_total,
                }
            )
        if group_total is not None and expression_specs:
            static_known_sum = static_sum
            for spec in expression_specs:
                if len(expression_specs) == 1:
                    continue
                # We can't split; no sum check beyond static vs total.
            if len(expression_specs) == 1:
                assigned = [leg for leg in legs_out if leg["group"] == list(group)]
                assigned_sum = sum(
                    (leg["formula_quantity"] or 0.0)
                    for leg in assigned
                    if leg["formula_quantity"] is not None
                )
                if abs(assigned_sum - float(group_total)) > max(1e-6, abs(float(group_total)) * 1e-6):
                    conflict = True
                    status = "conflict"
                    notes.append(
                        f"组 {_group_label(group)} 的分腿公式合计 {assigned_sum} 与组应付 {group_total} 不一致。"
                    )
    # Merge groups that only exist in actual legs (e.g. terms ambiguous or spec missing).
    for group in actual_groups:
        if group in spec_groups:
            continue
        group_total = group_results.get(group, {}).get("quantity")
        legs_out.append(
            {
                "index": None,
                "from": group[0],
                "to": None,
                "asset_type": group[1],
                "symbol": group[2],
                "unit": _unit_for(group[1]),
                "listed_quantity": None,
                "listed_quantity_kind": None,
                "formula_quantity": group_total,
                "formula_status": "derived_from_execution_path" if group_total is not None else "unknown",
                "basis": "no clause transfer spec available; group amount comes from execution evidence",
                "group": list(group),
                "group_formula_total": group_total,
            }
        )

    # Aggregate by asset and cash total.
    cash_total: Optional[float] = None
    by_asset: Dict[str, float] = {}
    all_groups_known = bool(group_results) and all(
        item.get("quantity") is not None for item in group_results.values()
    )
    if all_groups_known:
        for group, result in group_results.items():
            key = group[1] if group[1] == "CASH" else f"{group[1]}:{group[2]}"
            by_asset[key] = by_asset.get(key, 0.0) + float(result["quantity"])
        cash_total = sum(
            float(result["quantity"]) for group, result in group_results.items() if group[1] == "CASH"
        )
    if status == "known" and conflict:
        status = "conflict"
    if status == "known" and not all_groups_known:
        status = "partial"

    # Event-reported and computed shortfall.
    shortfall_event = None
    if shortfall_groups is not None:
        shortfall_event = {
            "by_group": [
                {
                    "from": group[0],
                    "asset_type": group[1],
                    "symbol": group[2],
                    "quantity": qty,
                    "unit": _unit_for(group[1]),
                }
                for group, qty in sorted(shortfall_groups.items())
            ],
            "cash_total": sum(q for group, q in shortfall_groups.items() if group[1] == "CASH"),
            "source": "CONTRACT_DEFAULTED.shortfall_by_from",
        }

    shortfall_vs_actual = None
    if all_groups_known:
        diffs = []
        for group, result in sorted(group_results.items()):
            formula_qty = float(result["quantity"])
            actual_qty = actual_totals.get(group, 0.0)
            diff = formula_qty - actual_qty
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
        shortfall_vs_actual = {
            "by_group": diffs,
            "cash_total": sum(d["quantity"] for d in diffs if d["asset_type"] == "CASH"),
            "quantity_total_by_asset": {
                key: sum(d["quantity"] for d in diffs if (d["asset_type"] == "CASH" and key == "CASH") or (f"{d['asset_type']}:{d['symbol']}" == key))
                for key in {d["asset_type"] if d["asset_type"] == "CASH" else f"{d['asset_type']}:{d['symbol']}" for d in diffs}
            },
            "source": "formula_groups_minus_actual_legs",
        }

    # Distinguish full fill from partial/default for the caller.
    if fill_ratio is not None and fill_ratio < 1.0 - _EPS:
        fill_state = "partial_or_default_scaled"
    elif defaulted_event is not None:
        fill_state = "defaulted"
    else:
        fill_state = "full"

    return {
        "status": status,
        "source": "execution_path" if specs else "execution_path_without_terms",
        "fill_state": fill_state,
        "cash_total": cash_total,
        "by_asset": dict(sorted(by_asset.items())) if all_groups_known else {},
        "by_group": [
            {
                "from": group[0],
                "asset_type": group[1],
                "symbol": group[2],
                "quantity": result.get("quantity"),
                "actual": result.get("actual", actual_totals.get(group, 0.0)),
                "shortfall_event": result.get("shortfall_event"),
                "basis": result.get("basis"),
                "consistent": bool(result.get("consistent", True)),
                "unit": _unit_for(group[1]),
            }
            for group, result in sorted(group_results.items())
        ],
        "legs": sorted(
            legs_out,
            key=lambda leg: (leg.get("index") if leg.get("index") is not None else 10**9, leg.get("from") or ""),
        ),
        "shortfall_vs_actual": shortfall_vs_actual,
        "shortfall_event": shortfall_event,
        "fill_ratio": fill_ratio,
        "fill_ratio_source": fill_ratio_source,
        "notes": notes,
    }


# ---------------------------------------------------------------------------
# Rights transfer views
# ---------------------------------------------------------------------------
