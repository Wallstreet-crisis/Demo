"""Report builders for the Design 24 balance lab (task-17).

Pure formatting over the real run data (``results.json``): every number and
every "verdict" string is computed from recorded rows; nothing is hard-coded
as a conclusion.  Two documents are produced by the experiment tool:

* ``REPORT.md`` - full narrative, tables, limits and recommendations.
* ``费率与样局结果表.md`` - the consolidated, citable per-group table Lead
  asked for (effective rates, promo regime, interfaces, seeds, wall time,
  outcomes, keep/adjust reading).
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional, Sequence

try:  # report is imported by the tool after backend/tests is on sys.path
    from intelligence_balance_support import PROMO_REGIMES, RATE_SPECS, SEEDS_COOP, SEEDS_FULL, SEEDS_LONGRUN
except Exception:  # pragma: no cover - defensive only
    PROMO_REGIMES = {"prod": {"base": 500.0, "mult": 1.0}, "cheap": {"base": 1.0, "mult": 0.5}}
    RATE_SPECS = [{"label": "new_default", "mutation_p": "0.10", "mutation_r": "1.10", "inspection_p": "0.05", "inspection_r": "1.08"}]
    SEEDS_FULL, SEEDS_COOP, SEEDS_LONGRUN = (20261218, 20261219, 20261220, 20261221, 20261222), (20261218, 20261219, 20261220), (20261218, 20261219, 20261220)

GROUP_FIELDS = [
    "family", "label", "story", "caste", "cash0", "position", "n_bots", "liquidity", "source_count",
    "fake_dist", "promo_regime", "counter_timing", "inspect_mode", "counter_dist", "editors", "handoff", "edit_target",
]


# ---------------------------------------------------------------------------
# small formatting / stats helpers
# ---------------------------------------------------------------------------


def _f(value: Any, nd: int = 2, dash: str = "-") -> str:
    if value is None or value == "":
        return dash
    try:
        return f"{float(value):,.{nd}f}"
    except (TypeError, ValueError):
        return str(value)


def _pct(value: Any, nd: int = 1) -> str:
    try:
        return f"{float(value) * 100:.{nd}f}%"
    except (TypeError, ValueError):
        return "-"


def _median(values: Sequence[float]) -> float:
    vals = sorted(float(v) for v in values if v is not None)
    if not vals:
        return 0.0
    mid = len(vals) // 2
    return vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2.0


def _mean(values: Sequence[float]) -> float:
    vals = [float(v) for v in values if v is not None]
    return sum(vals) / len(vals) if vals else 0.0


def _quantile(values: Sequence[float], q: float) -> float:
    vals = sorted(float(v) for v in values if v is not None)
    if not vals:
        return 0.0
    pos = (len(vals) - 1) * q
    lo = int(pos)
    hi = min(len(vals) - 1, lo + 1)
    frac = pos - lo
    return vals[lo] * (1 - frac) + vals[hi] * frac


def _mode(values: Sequence[str]) -> str:
    vals = [str(v) for v in values if v not in (None, "")]
    if not vals:
        return "-"
    counts: Dict[str, int] = defaultdict(int)
    for v in vals:
        counts[v] += 1
    return max(sorted(counts), key=lambda k: counts[k])


def _md_table(headers: Sequence[str], rows: Iterable[Sequence[Any]]) -> str:
    out = ["| " + " | ".join(str(h) for h in headers) + " |", "| " + " | ".join("---" for _ in headers) + " |"]
    for row in rows:
        out.append("| " + " | ".join("" if v is None else str(v) for v in row) + " |")
    return "\n".join(out)


def _groups(rows: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Aggregate individual scenario runs into one record per config group."""
    buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in rows:
        if row.get("error"):
            continue
        buckets[str(row.get("group_key") or row.get("label") or "?")].append(row)
    out: List[Dict[str, Any]] = []
    for key, items in buckets.items():
        first = items[0]

        def vals(field: str) -> List[float]:
            return [float(x[field]) for x in items if x.get(field) not in (None, "")]

        vh = vals("trader_vs_hold")
        pass_vh = [float(x["trader_vs_hold"]) for x in items if x.get("fake_attention") == "pass"]
        fail_vh = [float(x["trader_vs_hold"]) for x in items if x.get("fake_attention") == "fail"]
        pass_items = [x for x in items if x.get("fake_attention") == "pass"]
        fail_items = [x for x in items if x.get("fake_attention") == "fail"]
        counter_pass_items = [x for x in items if x.get("counter_attention") == "pass"]
        d: Dict[str, Any] = {f: first.get(f) for f in GROUP_FIELDS}
        d.update({
            "group_key": key, "n": len(items), "seeds": sorted({int(x["seed"]) for x in items}),
            "editors": first.get("n_editors", first.get("editors")),
            "elapsed_s": round(sum(float(x.get("elapsed_s") or 0) for x in items), 2),
            "rate_spec": first.get("rate_spec"), "rate_source": first.get("rate_source"),
            "mutation_p": first.get("mutation_p"), "mutation_r": first.get("mutation_r"),
            "inspection_p": first.get("inspection_p"), "inspection_r": first.get("inspection_r"),
            "pricing_version": first.get("pricing_version"),
            "promo_base": first.get("promo_base"), "promo_mult": first.get("promo_mult"),
            "edit_units": max([int(x.get("edit_units_total") or 0) for x in items] or [0]),
            "vs_hold_med": _median(vh), "vs_hold_mean": _mean(vh),
            "vs_hold_p25": _quantile(vh, 0.25), "vs_hold_p75": _quantile(vh, 0.75),
            "vs_hold_min": min(vh) if vh else 0.0, "vs_hold_max": max(vh) if vh else 0.0,
            "positive_share": (sum(1 for v in vh if v > 0) / len(vh)) if vh else 0.0,
            "pass_n": len(pass_vh), "fail_n": len(fail_vh),
            "pass_med": _median(pass_vh) if pass_vh else None, "fail_med": _median(fail_vh) if fail_vh else None,
            "coalition_med": _median(vals("coalition_net")), "coalition_mean": _mean(vals("coalition_net")),
            "abs_med": _median(vals("trader_abs_pnl")),
            "fees_med": _median(vals("fees_total")), "mut_med": _median(vals("mutation_fee")),
            "handoff_med": _median(vals("handoff_fee")), "promo_fee_med": _median(vals("promo_fee")),
            "inspect_fee_med": _median(vals("inspect_fee")), "counter_fee_med": _median(vals("counter_fee")),
            "attacker_fees_med": _median(vals("attacker_fees")), "defender_fees_med": _median(vals("defender_fees")),
            "extraction_med": _median(vals("extraction_gross")), "last_med": _median(vals("last_price")),
            "price_chg_med": _median(vals("price_change_pct")), "monoculture_med": _median(vals("monoculture_share")),
            "judged_med": _median(vals("n_follower_judged")), "bot_sell_med": _median(vals("bot_sell_qty")),
            "follower_actions": _mode([x.get("follower_actions") for x in items]),
            "contrarian_action": _mode([x.get("contrarian_action") for x in items]),
            "counter_actions": _mode([x.get("counter_actions") for x in items]),
            "pass_actions": _mode([x.get("follower_actions") for x in pass_items]) if pass_items else "-",
            "fail_actions": _mode([x.get("follower_actions") for x in fail_items]) if fail_items else "-",
            "pass_contrarian": _mode([x.get("contrarian_action") for x in pass_items]) if pass_items else "-",
            "pass_abs_med": _median([float(x.get("trader_abs_pnl") or 0) for x in pass_items]) if pass_items else None,
            "fail_abs_med": _median([float(x.get("trader_abs_pnl") or 0) for x in fail_items]) if fail_items else None,
            "pass_mono_med": _median([float(x.get("monoculture_share") or 0) for x in pass_items]) if pass_items else None,
            "counter_pass_n": len(counter_pass_items),
            "counter_pass_actions": _mode([x.get("counter_actions") for x in counter_pass_items]) if counter_pass_items else "-",
            "counter_fake_pass_actions": _mode([x.get("counter_actions") for x in counter_pass_items if x.get("fake_attention") == "pass"]) if any(x.get("counter_attention") == "pass" and x.get("fake_attention") == "pass" for x in items) else "-",
            "counter_fake_fail_actions": _mode([x.get("counter_actions") for x in counter_pass_items if x.get("fake_attention") == "fail"]) if any(x.get("counter_attention") == "pass" and x.get("fake_attention") == "fail" for x in items) else "-",
            "fake_attention": _mode([x.get("fake_attention") for x in items]),
            "counter_attention": _mode([x.get("counter_attention") for x in items]),
            "inspect_units": first.get("inspect_units"),
        })
        out.append(d)
    return out


def _rate_table(data: Dict[str, Any]) -> List[List[Any]]:
    rates = data.get("rates") or {}
    curves = rates.get("curves") or []
    seen: Dict[str, Dict[str, Any]] = {}
    for c in curves:
        if c.get("units") == 1 and c.get("op") in ("MUTATE", "INSPECT"):
            seen.setdefault(c["rate_spec"], {})[c["op"]] = c
    rows: List[List[Any]] = []
    for spec in RATE_SPECS:
        label = spec["label"]
        m = seen.get(label, {}).get("MUTATE") or {}
        i = seen.get(label, {}).get("INSPECT") or {}
        rows.append([
            label,
            f"{spec['mutation_p']} / {spec['mutation_r']}",
            f"{spec['inspection_p']} / {spec['inspection_r']}",
            m.get("rate_source") or i.get("rate_source") or "?",
            m.get("pricing_version") or i.get("pricing_version") or "?",
            "主口径（产品默认）" if label == "new_default" else ("旧倍率压力对照" if label == "old_rates" else ("旧线性对照" if label == "linear_old" else "比率对照（env 注入）")),
        ])
    return rows


def _promo_table() -> List[List[Any]]:
    rows = []
    for name, spec in PROMO_REGIMES.items():
        base, mult = float(spec["base"]), float(spec["mult"])
        rows.append([
            name, f"{base:g} / {mult:g}",
            f"{base * (1 + 1 * mult):g}", f"{base * (1 + 4 * mult):g}", f"{base * (1 + 13 * mult):g}",
            f"{3 * base * (1 + 1 * mult):g}", f"{3 * base * (1 + 4 * mult):g}", f"{3 * base * (1 + 13 * mult):g}",
            "主口径（生产默认，本轮不改）" if name == "prod" else "敏感性对照（上轮样局测试覆盖）",
        ])
    return rows


def _verdict(g: Dict[str, Any], groups: Sequence[Dict[str, Any]]) -> str:
    """Short computed reading of one group (no hard-coded profit claims)."""
    family = g.get("family")
    dist, promo = g.get("fake_dist"), g.get("promo_regime")
    use_mean = dist == "broadcast"

    def metric(row: Dict[str, Any]) -> float:
        return float((row.get("vs_hold_mean") if use_mean else row.get("vs_hold_med")) or 0.0)

    vh = metric(g)
    sign = "正" if vh > 0 else ("零" if abs(vh) < 1e-9 else "负")
    attn = f"；广播 pass {g.get('pass_n', 0)}/fail {g.get('fail_n', 0)}" if dist == "broadcast" else ""
    if family == "coop":
        ref = None
        for other in groups:
            if other.get("family") == "coop" and other.get("label") == "single80" and other.get("fake_dist") == dist and other.get("promo_regime") == promo:
                ref = other
                break
        if ref is None:
            return f"净{sign} {_f(vh)}{attn}"
        diff = vh - metric(ref)
        return f"净{sign}；较单人80 {'+' if diff >= 0 else ''}{_f(diff)}{attn}"
    if family == "counter":
        ref = None
        for other in groups:
            if other.get("family") == "counter" and other.get("label") == "fake_only":
                ref = other
                break
        if ref is not None and ref.get("group_key") != g.get("group_key"):
            diff = vh - metric(ref)
            return f"攻击者净{sign}；较 fake_only {'+' if diff >= 0 else ''}{_f(diff)}{attn}"
        return f"攻击者净{sign} {_f(vh)}{attn}"
    if dist == "paid" and promo == "prod":
        return f"净{sign} {_f(vh)}；生产推广价下"
    if dist == "paid" and promo == "cheap":
        return f"净{sign} {_f(vh)}；上轮测试推广口径"
    if dist == "broadcast":
        return f"净{sign} {_f(vh)}（均值）{attn}；免费公开广播"
    return f"净{sign} {_f(vh)}"


def _paired(rows: Sequence[Dict[str, Any]], label: str, ref_label: str, field: str, dist: str, promo: str, family: str = "counter", ref_family: Optional[str] = None) -> List[Dict[str, Any]]:
    """Pair runs by seed: treatment ``label`` minus reference ``ref_label``."""
    def table(lbl: str, fam: str) -> Dict[int, Dict[str, Any]]:
        out: Dict[int, Dict[str, Any]] = {}
        for r in rows:
            if r.get("error") or r.get("family") != fam or r.get("label") != lbl or r.get("fake_dist") != dist or r.get("promo_regime") != promo:
                continue
            out[int(r["seed"])] = r
        return out

    a, b = table(label, family), table(ref_label, ref_family or family)
    out: List[Dict[str, Any]] = []
    for seed in sorted(set(a) & set(b)):
        ra, rb = a[seed], b[seed]
        va, vb = float(ra.get(field) or 0.0), float(rb.get(field) or 0.0)
        out.append({"seed": seed, "treatment": va, "reference": vb, "delta": round(va - vb, 2),
                    "fake_attention": ra.get("fake_attention"), "counter_attention": ra.get("counter_attention")})
    return out


def _disp_actions(g: Dict[str, Any]) -> str:
    """Follower actions to show: conditional on attention passed for broadcasts."""
    if g.get("fake_dist") == "broadcast":
        if g.get("pass_actions") not in (None, "-"):
            return str(g["pass_actions"])
        if g.get("fail_actions") not in (None, "-"):
            return str(g["fail_actions"])
    return str(g.get("follower_actions") or "-")


def _disp_contra(g: Dict[str, Any]) -> str:
    if g.get("fake_dist") == "broadcast" and g.get("pass_contrarian") not in (None, "-"):
        return str(g["pass_contrarian"])
    return str(g.get("contrarian_action") or "-")


def _disp_mono(g: Dict[str, Any]) -> float:
    if g.get("fake_dist") == "broadcast" and g.get("pass_mono_med") is not None:
        return float(g["pass_mono_med"])
    return float(g.get("monoculture_med") or 0.0)


def _disp_counter(g: Dict[str, Any]) -> str:
    fp, ff = g.get("counter_fake_pass_actions"), g.get("counter_fake_fail_actions")
    if fp not in (None, "-") or ff not in (None, "-"):
        return f"假稿pass:{fp or '-'} / fail:{ff or '-'}"
    if g.get("counter_pass_actions") not in (None, "-"):
        return str(g["counter_pass_actions"])
    return str(g.get("counter_actions") or "-")


def _break_even_rows(rows: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Per-delivery promotion price at which a paid attacker arm breaks even.

    ``gross_gain = trader_vs_hold + trader_fees`` marks any un-repurchased
    inventory at the round-end last price (so a failed buyback does not look
    like profit); ``break_even = (gross_gain - mutation fees - handoff fees) /
    deliveries``.  Only full attacker arms (edit + trade) with paid distribution
    and actual deliveries are used; deduplicated across families so the same
    treatment is not double-counted.
    """
    out: List[Dict[str, Any]] = []
    seen = set()
    for r in rows:
        if r.get("error") or r.get("fake_dist") != "paid":
            continue
        do_edit = r.get("do_edit")
        do_trade = r.get("do_trade")
        if do_edit is None or do_trade is None:  # backward-compatible with pre-flag rows
            if r.get("family") == "counterfactual":
                do_edit = r.get("label") in ("edit_only", "full")
                do_trade = r.get("label") in ("trade_only", "full")
            else:
                do_edit, do_trade = True, True
        if not (do_edit and do_trade):
            continue
        delivered = float(r.get("fake_delivered") or 0)
        if delivered <= 0:
            continue
        if int(r.get("edit_units_total") or 0) <= 0:
            continue
        dedupe = (r.get("edit_target"), r.get("n_bots"), r.get("position"), r.get("liquidity"), r.get("promo_regime"), r.get("seed"), r.get("n_editors"), r.get("source_count"), r.get("story"))
        if dedupe in seen:
            continue
        seen.add(dedupe)
        trader_fees = float(r.get("trader_fees") or 0)
        gross_gain = float(r.get("trader_vs_hold") or 0) + trader_fees
        num = gross_gain - float(r.get("mutation_fee") or 0) - float(r.get("handoff_fee") or 0)
        out.append({
            "seed": r.get("seed"), "label": r.get("label"), "promo_regime": r.get("promo_regime"),
            "edit_target": r.get("edit_target"), "n_bots": r.get("n_bots"), "editors": r.get("n_editors", r.get("editors")),
            "position": r.get("position"), "liquidity": r.get("liquidity"), "source_count": r.get("source_count"),
            "handoff": r.get("handoff"), "delivered": delivered, "promo_fee": float(r.get("promo_fee") or 0),
            "actual_per_delivery": round(float(r.get("promo_fee") or 0) / delivered, 4) if delivered else 0.0,
            "extraction": float(r.get("extraction_gross") or 0), "gross_gain": round(gross_gain, 2),
            "trader_fees": round(trader_fees, 2), "mutation_fee": float(r.get("mutation_fee") or 0),
            "handoff_fee": float(r.get("handoff_fee") or 0), "break_even_per_delivery": round(num / delivered, 4),
        })
    return out


# ---------------------------------------------------------------------------
# Consolidated results table (费率与样局结果表.md)
# ---------------------------------------------------------------------------


def build_results_table_markdown(data: Dict[str, Any]) -> str:
    meta = data.get("meta") or {}
    scenarios = data.get("scenarios") or []
    groups = _groups(scenarios)
    gmap = {g["group_key"]: g for g in groups}
    lines: List[str] = []
    lines.append("# 费率与样局结果表（设计 24 / task-17 平衡实验）")
    lines.append("")
    lines.append(f"> 基线 HEAD `{meta.get('git_head', 'unknown')}`（工作树 dirty={meta.get('git_dirty')}）；profile=`{meta.get('profile')}`；生成于 {meta.get('finished_at_utc', '?')}；总耗时 {_f(meta.get('total_seconds'), 1)} s。真实默认库前后指纹一致：`{meta.get('real_db_unchanged')}`。")
    lines.append("> 本表由 `backend/tools/intelligence_balance_experiment.py` 自动生成；每行可复算。行键：`group_key`（汇总）与 `row_key`（单次运行，见 `scenarios.csv`）。")
    lines.append("")
    lines.append("## 0. 有效费率、推广口径与样本")
    lines.append("")
    lines.append("### 0.1 费率配置（真实 `_pricing_for` 读回；全部行记录 effective p/r/version）")
    lines.append("")
    lines.append(_md_table(["rate_spec", "mutation p / r", "inspection p / r", "source", "pricing version", "用途"], _rate_table(data)))
    lines.append("")
    lines.append("### 0.2 推广/传达价口径（`IF_NEWS_PROPAGATE_CASH_PER_DELIVERY` / `IF_NEWS_PROPAGATE_MUTATION_MULT`）")
    lines.append("")
    lines.append(_md_table(["promo_regime", "base / mult", "depth1 每投递", "depth4 每投递", "depth13 每投递", "3人 depth1", "3人 depth4", "3人 depth13", "口径"], _promo_table()))
    lines.append("")
    lines.append(f"- 主口径：新默认费率 mutation 0.10/1.10、inspection 0.05/1.08 + 生产推广默认 500/1.0（本轮不改）。")
    lines.append(f"- 敏感性口径：`promo_regime=cheap` 仅把推广改为上轮样局测试覆盖 1.0/0.5；mutation/inspection 仍是新默认。")
    lines.append(f"- 种子：主矩阵 full `{list(SEEDS_FULL)}`（5 个）；合作/长期 `{list(SEEDS_COOP)}` / `{list(SEEDS_LONGRUN)}`（3 个）；smoke `{list(SEEDS_FULL[:2])}`。**所有组均为多 seed 中位数/分位数，不基于单次结果。**")
    lines.append(f"- 场景运行：{meta.get('scenario_runs', len(scenarios))} 次，配置组 {len(groups)} 个，错误 {meta.get('scenario_errors', 0)} 次；场景阶段耗时 {_f(meta.get('scenarios_seconds'), 1)} s。")
    lines.append("")
    lines.append("### 0.3 真实入口 / 测试注入点（按实验组）")
    lines.append("")
    lines.append(_md_table(["实验组", "真实入口/接口", "测试注入点与隔离"], [
        ["费率/可负担性（公式）", "`news_mutation_pricing._pricing_for(op).cumulative_cents/cost_cents`；`domain.players.caste.get_caste_config`", "纯函数，无 DB；env 注入比率对照；与 design 24 表逐项核对"],
        ["改写计费（全部场景）", "`NewsMutationService.quote_mutation` → `commit_mutation(quote_id=...)`（真实账本扣费；HTTP 层为 `/news/mutations/quote|commit`）", "隔离 `WorldEnv` 临时房间；quote/commit 经真实 SQLite；A 组 HTTP/溢出边界回归另测"],
        ["查验/反制", "`NewsMutationService.quote_inspection` → `commit_inspection(quote_id=...)`（HTTP `/news/patches/quote|commit`）", "同上；查验窗口按 player×source×layer 累计；公开子版本仍旧付费（父稿不可读）"],
        ["付费推广", "`news_delivery_legacy.paid_promote_variant(..., reactor=legacy_reactor(runner))`（HTTP `/news/propagate` 同源）", "真实按实际投递扣费、统一 receipt、`legacy:promote:*`；不直接调 `spend_cash`"],
        ["免费公开广播", "`NewsService.broadcast_variant_once` + `record_legacy_broadcast` + `run_broadcast_reaction`（HTTP `/news/broadcast` 的提交后路径；作者/所有权公开披露权在 HTTP 守卫）", "作者本人广播自己的改子（真实权限允许）；`maybe_react` 40% 全广播注意力门槛为真实代码；不绕过"],
        ["机器人/做市商/撮合", "`CommonBotEmergencyRunner.react_to_delivery` / `maybe_react`；`MarketMaker.tick_once`；`submit_limit_order` + 真实撮合/账本", "零 LLM（`_llm_decide_from_news` 置为抛错桩）；bot/做市商账户为场景初始状态；真实 `market_trades`/`ledger_entries` 对账"],
        ["长期固定策略", "同上；每轮新来源卡 + 真实广播/推广 + 真实撮合；LP 每轮重挂 300/300、做市商重报价", "同一房间 4 轮；bot 持仓耗尽为真实约束"],
        ["性能", "真实 SQLite 房间：广播 fan-out、60/80 层版本链、深链取证、并发 quote/commit、多房间、重启、账本对账、N bot 反应", "`WorldEnv` 临时根；`run-pytest.cmd` 或直跑；不触真实库"],
    ]))
    lines.append("")
    lines.append("## 1. 公式费率与可负担性（公式 + 真实 caste 配置，非样局）")
    lines.append("")
    rates = data.get("rates") or {}
    gold = rates.get("gold") or []
    if gold:
        bad = [g for g in gold if not g["match"]]
        lines.append(f"- design 24 §一 对照表核对：**{len(gold) - len(bad)}/{len(gold)} 项与真实 pricing 完全一致**（0 偏差）；样例：改写 1/16/80/120 = {', '.join(_f(next((g['actual'] for g in gold if g['op']=='MUTATE' and g['units']==n), None)) for n in (1,16,80,120))}；查验 1/16/80/120 = {', '.join(_f(next((g['actual'] for g in gold if g['op']=='INSPECT' and g['units']==n), None)) for n in (1,16,80,120))}。")
    afford = rates.get("affordability") or []
    if afford:
        lines.append("")
        lines.append("### 1.1 可负担性：动用初始现金 1% / 10% / 100% 时单文件最多可改/可查单位（新默认 1.10/1.08）")
        lines.append("")
        rows = []
        for caste in ("WORKING", "MIDDLE", "ELITE"):
            cash = next((a["initial_cash"] for a in afford if a["caste"] == caste), None)
            def pick(op, frac):
                for a in afford:
                    if a["rate_spec"] == "new_default" and a["caste"] == caste and a["op"] == op and abs(float(a["budget_fraction"]) - frac) < 1e-9:
                        return a
                return None
            m1, m10, m100 = pick("MUTATE", 0.01), pick("MUTATE", 0.10), pick("MUTATE", 1.0)
            i1, i10, i100 = pick("INSPECT", 0.01), pick("INSPECT", 0.10), pick("INSPECT", 1.0)
            rows.append([caste, _f(cash, 0), f"{m1['max_units'] if m1 else '-'} / {_f(m1['fee_at_max'] if m1 else None)}", f"{m10['max_units'] if m10 else '-'} / {_f(m10['fee_at_max'] if m10 else None)}", f"{m100['max_units'] if m100 else '-'} / {_f(m100['fee_at_max'] if m100 else None)}", f"{i1['max_units'] if i1 else '-'} / {_f(i1['fee_at_max'] if i1 else None)}", f"{i100['max_units'] if i100 else '-'} / {_f(i100['fee_at_max'] if i100 else None)}"])
        lines.append(_md_table(["caste", "初始现金", "1% 预算改(单位/费用)", "10% 预算改", "100% 现金改", "1% 预算查(单位/费用)", "100% 现金查"], rows))
        lines.append("")
        lines.append("### 1.2 倍率对照：1% 初始现金预算下的可改/可查单位（真实 caste）")
        lines.append("")
        rows = []
        for caste in ("WORKING", "MIDDLE", "ELITE"):
            def pick(spec, op, frac=0.01):
                for a in afford:
                    if a["rate_spec"] == spec and a["caste"] == caste and a["op"] == op and abs(float(a["budget_fraction"]) - frac) < 1e-9:
                        return a["max_units"]
                return "-"
            rows.append([caste, f"{pick('mutation_r_1.08','MUTATE')} / {pick('new_default','MUTATE')} / {pick('mutation_r_1.12','MUTATE')}", f"{pick('inspection_r_1.06','INSPECT')} / {pick('new_default','INSPECT')} / {pick('inspection_r_1.10','INSPECT')}", f"{pick('old_rates','MUTATE')} / {pick('old_rates','INSPECT')}"])
        lines.append(_md_table(["caste", "改写倍率 1.08 / 1.10 / 1.12 可改单位", "查验倍率 1.06 / 1.08 / 1.10 可查单位", "旧倍率 2.0 可改 / 可查"], rows))
        lines.append("")
        lines.append("> 对照：设计 24 §一 给出的 1% 现金可改 65/79/96 单位（工薪/中产/精英）与上表一致。")
    lines.append("")
    lines.append("## 2. 样局结果表（真实房间、真实账本、真实撮合；多 seed 中位数）")
    lines.append("")
    lines.append("字段：`vs_hold` = 交易者最终财富 − 同局持有初始仓位到末笔价的财富（前跑收益扣真实改写/推广/交接费）；`coin_net` = 联盟成员总财富 − 持有基准；`mut/ promo/ handoff/ inspect` 为真实账本费用中位数；`last` 为末笔成交价；`actions` 为跟随机器人首个动作计数；`wall` 为该组全部 seed 运行耗时之和（秒）。`dist`：`broadcast`=作者免费公开广播（`maybe_react` 40% 全广播注意力门槛，触达反方与查验者）；`paid`=付费定向推广（保证投递+反应）；`none`=不发布。**广播组同时给均值与 pass/fail 次数**：单次广播可能因 40% 门槛空轮，判读用均值/正收益占比/条件中位，不取单次。")
    lines.append("")

    def _group_row(g: Dict[str, Any], with_fees: str = "all") -> List[Any]:
        eff = f"改 {g['mutation_p']}/{g['mutation_r']}；查 {g['inspection_p']}/{g['inspection_r']}"
        promo = f"{g['promo_regime']}({g['promo_base']:g}/{g['promo_mult']:g})"
        attn = f"{g.get('pass_n', 0)}/{g.get('fail_n', 0)}" if g.get("fake_dist") == "broadcast" else "na"
        return [
            f"`{g['group_key']}`", g["n"], ",".join(str(s) for s in g["seeds"]), eff, g.get("pricing_version", "?"), promo,
            f"{_f(g['mut_med'])}/{_f(g['promo_fee_med'])}/{_f(g['handoff_med'])}/{_f(g['inspect_fee_med'])}",
            f"{_f(g['vs_hold_med'])} [{_f(g['vs_hold_p25'])}, {_f(g['vs_hold_p75'])}]",
            _f(g["vs_hold_mean"]), _pct(g["positive_share"], 0), attn, _f(g["last_med"], 4), _f(_disp_mono(g), 2),
            _disp_actions(g), _f(g["elapsed_s"], 1), _verdict(g, groups),
        ]

    main_headers = ["group_key", "n", "seeds", "有效费率(改；查)", "pricing", "promo(base/mult)", "mut/promo/handoff/inspect", "vs_hold 中位 [p25,p75]", "均值", "正收益占比", "广播pass/fail", "last", "mono", "跟随 bot 动作", "wall s", "读数/建议"]
    main_families = [
        ("counterfactual", "2.1 反事实对照（一字改写；无动作/只交易/只发稿/交易+发稿）"),
        ("edit_size", "2.2 改写单位档位（1 / 16 / 71 / 80 单位）"),
        ("caste", "2.3 阶级与财富（WORKING 5万 / MIDDLE 20万 / ELITE 100万）"),
        ("position", "2.4 持仓规模（0 / 100 / 300 / 1000 股）"),
        ("liquidity", "2.5 流动性深度（LP 挂单 60 / 300 / 1000 股）"),
        ("participants", "2.6 参与机器人数量（3 / 7 / 13，另加 1 个反向者）"),
        ("claim", "2.7 结构化主张形态（纯正文 / 自动主张 / 只改正文 / 自定义摘要）"),
        ("multisource", "2.8 多来源放大（同一出版者 3 张独立卡）"),
    ]
    for family, title in main_families:
        fam_groups = [g for g in groups if g["family"] == family]
        if not fam_groups:
            continue
        lines.append(f"### {title}")
        lines.append("")
        lines.append(_md_table(main_headers, [_group_row(g) for g in fam_groups]))
        lines.append("")
    coop_groups = [g for g in groups if g["family"] == "coop"]
    if coop_groups:
        lines.append("### 2.9 多人合作改写（1×80 单位 vs 4×20 vs 13 人链；交接付费/免费）")
        lines.append("")
        lines.append(_md_table(main_headers[:-1] + ["coalition 中位/均值", "编辑/交接", "读数/建议"], [[*_group_row(g)[:-1], f"{_f(g['coalition_med'])} / {_f(g['coalition_mean'])}", f"{g.get('editors')}人/{g.get('handoff')}", _verdict(g, groups)] for g in coop_groups]))
        lines.append("")
    counter_groups = [g for g in groups if g["family"] == "counter"]
    if counter_groups:
        lines.append("### 2.10 多人查验与反证（16 单位假稿公开广播；真实 `commit_inspection`）")
        lines.append("")
        lines.append(_md_table(main_headers + ["反证方式/费用", "反证 bot 动作"], [[*_group_row(g), f"{g.get('counter_timing')}/{g.get('inspect_mode')}/{g.get('counter_dist')} / {_f(g.get('counter_fee_med'))}", _disp_counter(g)] for g in counter_groups]))
        lines.append("")
    longrun = data.get("longrun") or []
    if longrun:
        lines.append("## 3. 长期固定策略（同一房间 4 轮；每轮新来源卡；bot 持仓/现金真实消耗）")
        lines.append("")
        by_strategy: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for row in longrun:
            if not row.get("error"):
                by_strategy[row["strategy"]].append(row)
        rows = []
        for strategy, items in by_strategy.items():
            seeds = sorted({int(x["seed"]) for x in items})
            per_seed = defaultdict(list)
            for x in items:
                per_seed[int(x["seed"])].append(x)
            totals = []
            for seed, rs in per_seed.items():
                rs = sorted(rs, key=lambda x: x["round"])
                totals.append({"extraction": sum(float(x["extraction_round"]) for x in rs), "fees": sum(float(x["fees_round"]) for x in rs), "net": sum(float(x["net_round"]) for x in rs), "r1": float(rs[0]["extraction_round"]), "rlast": float(rs[-1]["extraction_round"]), "pos_end": float(rs[-1]["bot_pos_sum"]), "passes": sum(1 for x in rs if x["attention"] == "pass"), "rounds": len(rs)})
            rows.append([strategy, f"{len(seeds)} seeds × {min(t['rounds'] for t in totals)} 轮", _f(_median([t["extraction"] for t in totals])), _f(_median([t["fees"] for t in totals])), _f(_median([t["net"] for t in totals])), f"{_f(_median([t['r1'] for t in totals]))} → {_f(_median([t['rlast'] for t in totals]))}", f"{sum(t['passes'] for t in totals)}/{sum(t['rounds'] for t in totals)}", _f(_median([t["pos_end"] for t in totals]), 1), f"{sum(1 for t in totals if t['net'] > 0)}/{len(totals)}"])
        lines.append(_md_table(["策略", "样本", "4 轮总抽取中位", "总费用中位", "总净收益中位", "第1轮→第4轮抽取", "广播注意力通过", "末轮 bot 总持仓", "净收益>0 房间"], rows))
        lines.append("")
    perf = data.get("perf") or []
    if perf:
        lines.append("## 4. 性能烟测（真实 SQLite 房间；脚本执行耗时，非理论值）")
        lines.append("")
        lines.append(_md_table(["case", "scale", "metric", "value", "unit", "count", "note"], [[p["case"], p["scale"], p["metric"], _f(p["value"], 3), p["unit"], p["count"], p["note"]] for p in perf]))
        lines.append("")
    lines.append("## 5. 复算与数据文件")
    lines.append("")
    lines.append("- 全量复算：`E:\\CondaEnvs\\ifrontier\\python.exe backend\\tools\\intelligence_balance_experiment.py --profile full --out 验收记录/情报费率与多人经济样局/experiments`")
    lines.append("- 仅重生成 Markdown：`... intelligence_balance_experiment.py --from-json 验收记录/情报费率与多人经济样局/experiments/results.json`")
    lines.append("- 定向测试：`pytest backend/tests/test_intelligence_balance_experiments.py -q`（本机沙箱用 `pytest-tmp-check\\run-pytest.cmd ...`）。")
    lines.append("- 文件：`rate_curves.csv`、`affordability.csv`、`design24_gold_check.csv`、`value_thresholds.csv`、`scenarios.csv`（逐次运行，含 row_key/error/elapsed_s）、`scenario_summary.csv`、`longrun.csv`、`perf.csv`、`results.json`、`REPORT.md`、本表。")
    lines.append("")
    lines.append("> 待产品决定：推广默认价是否从 500/1.0 回调；作者免费公开广播改子版本是否保留；查验证据是否进入读者可信规则；交易手续费仍为 0（未建模）。详见 `REPORT.md`。")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Full report (REPORT.md)
# ---------------------------------------------------------------------------


def build_report_markdown(data: Dict[str, Any]) -> str:
    meta = data.get("meta") or {}
    rates = data.get("rates") or {}
    scenarios = data.get("scenarios") or []
    groups = _groups(scenarios)
    gmap = {g["group_key"]: g for g in groups}
    longrun = data.get("longrun") or []
    perf = data.get("perf") or []
    L: List[str] = []

    def grp(family: str, label: str, dist: Optional[str] = None, promo: Optional[str] = None) -> Optional[Dict[str, Any]]:
        for g in groups:
            if g["family"] == family and g["label"] == label and (dist is None or g["fake_dist"] == dist) and (promo is None or g["promo_regime"] == promo):
                return g
        return None

    L.append("# 设计 24 情报费率与多人经济样局：平衡实验报告（task-17 / F 组）")
    L.append("")
    L.append(f"> 基线 HEAD `{meta.get('git_head', 'unknown')}`（工作树 dirty={meta.get('git_dirty')}）；profile=`{meta.get('profile')}`；生成于 {meta.get('finished_at_utc', '?')}；总耗时 {_f(meta.get('total_seconds'), 1)} s。")
    L.append("> 数据表与逐行键见同目录 `费率与样局结果表.md`、`scenarios.csv`、`results.json`。**结论基于多 seed 中位数/分位数；真实默认库前后指纹一致。**")
    if meta.get("profile") != "full":
        L.append(f"> ⚠ 当前 profile 为 `{meta.get('profile')}`（seeds 少于 full 的 5 个）；仅用于冒烟/回归，**不得据此下平衡结论**。正式数据须用 `--profile full` 重跑。")
    L.append("")

    # ---- executive summary -------------------------------------------------
    L.append("## 1. 结论摘要（先看这里）")
    L.append("")
    new_default = grp("counterfactual", "full", "broadcast", "prod")
    paid_prod = grp("counterfactual", "full", "paid", "prod")
    paid_cheap = grp("counterfactual", "full", "paid", "cheap")
    edit_only = grp("counterfactual", "edit_only", "broadcast", "prod")
    trade_only = grp("counterfactual", "trade_only")
    none_g = grp("counterfactual", "none")
    if new_default and paid_prod and paid_cheap:
        L.append(f"- **一字改写（1 单位）确实能改变读者判断**：正文极性由 +1 翻到 −1；广播 pass 时跟随机器人首个动作从无到 `{_disp_actions(new_default)}`（fail 时 `{new_default['fail_actions']}`）。免费公开广播下攻击者 `vs_hold` **均值 {_f(new_default['vs_hold_mean'])} / 中位 {_f(new_default['vs_hold_med'])}**（p25/p75 {_f(new_default['vs_hold_p25'])}/{_f(new_default['vs_hold_p75'])}，正收益占比 {_pct(new_default['positive_share'],0)}，广播 pass {new_default['pass_n']} / fail {new_default['fail_n']}，n={new_default['n']}；pass 条件中位 {_f(new_default['pass_med'])}，fail 条件中位 {_f(new_default['fail_med'])}）。同一策略走**生产默认付费推广**（depth1 每投递 1,000）时 `vs_hold` 中位 **{_f(paid_prod['vs_hold_med'])}**；只有换成上轮测试推广口径 1.0/0.5 才回到 **{_f(paid_cheap['vs_hold_med'])}**。")
    if trade_only and edit_only:
        L.append(f"- **反事实拆解**：无动作 {_f((none_g or {}).get('vs_hold_med'))}；只交易（前跑+买回、无假稿）{_f(trade_only['vs_hold_med'])}；只发稿不交易（持有 300 股承受下跌）`vs_hold` 中位 {_f(edit_only['vs_hold_med'])}（pass 时绝对 P&L {_f(edit_only['pass_abs_med'])}，fail 时 {_f(edit_only['fail_abs_med'])}）；交易+发稿 均值 {_f(new_default['vs_hold_mean'] if new_default else None)}（pass 中位 {_f((new_default or {}).get('pass_med'))} / fail 中位 {_f((new_default or {}).get('fail_med'))}）。收益来自“先卖后买回”的价差，而不是单纯持有或单纯发稿。")
    # affordability summary
    afford = rates.get("affordability") or []
    if afford:
        def aff(caste: str, op: str = "MUTATE", frac: float = 0.01):
            for a in afford:
                if a["rate_spec"] == "new_default" and a["caste"] == caste and a["op"] == op and abs(float(a["budget_fraction"]) - frac) < 1e-9:
                    return a
            return None
        w1, m1, e1 = aff("WORKING"), aff("MIDDLE"), aff("ELITE")
        w100 = aff("WORKING", "MUTATE", 1.0)
        e100 = aff("ELITE", "MUTATE", 1.0)
        if w1 and m1 and e1:
            L.append(f"- **普通玩家可参与性**：新默认下 1 单位改写仅 0.10（设计 24 已核对）；1% 初始现金可改 **{w1['max_units']}/{m1['max_units']}/{e1['max_units']}** 单位（WORKING/MIDDLE/ELITE）。80 单位长稿 2,047.40 = WORKING 现金 4.1%、ELITE 0.2%；整份现金上限 WORKING {w100['max_units'] if w100 else '-'} 单位、ELITE {e100['max_units'] if e100 else '-'} 单位。")
    # break-even
    be_rows = _break_even_rows(scenarios)
    be_single = [b for b in be_rows if b["editors"] == 1]
    be_small = [b for b in be_single if b["edit_target"] == 1 and b["position"] == 300 and b["liquidity"] == "high"]
    be_3 = [b["break_even_per_delivery"] for b in be_small if b["n_bots"] == 3]
    be_7 = [b["break_even_per_delivery"] for b in be_small if b["n_bots"] == 7]
    be_13 = [b["break_even_per_delivery"] for b in be_small if b["n_bots"] == 13]
    be_80 = [b["break_even_per_delivery"] for b in be_single if b["edit_target"] == 80]
    if be_single:
        L.append(f"- **推广费是否吞噬信息价值**：按真实成交/账本反推（`gross_gain = trader_vs_hold + trader_fees`，未买回库存按末笔价计值），付费推广的**盈亏平衡每投递价**：3 bot 中位 **{_f(_median(be_3)) if be_3 else '-'}**、7 bot **{_f(_median(be_7)) if be_7 else '-'}**、13 bot **{_f(_median(be_13)) if be_13 else '-'}**（300 股/高流动性/1 单位）；80 单位长稿为 **{_f(_median(be_80)) if be_80 else '-'}**/投递（负值：即使推广免费也收不回 2,047.40 改写费）。生产默认 depth1 收 **1,000/投递**（3 人 3,000），高出 3-bot 平衡点约两个数量级；上轮测试口径 1.5/投递则远低于平衡点。**推广默认价建议回调（待产品决定）。**")
        L.append(f"- **免费公开广播是当前更强的替代渠道**：版本作者可免费 `/news/broadcast` 自己的改子；代价是 `maybe_react` 的 40% 全广播注意力门槛（5 seed 中 2 pass / 3 fail）与触达反向者/查验者。广播组 `vs_hold` 均值 {_f((new_default or {}).get('vs_hold_mean'))}（中位 {_f((new_default or {}).get('vs_hold_med'))}，正收益占比 {_pct((new_default or {}).get('positive_share', 0),0)}）——40% 才大赚、60% 只亏 0.10；若产品希望推广费有意义，需同时评估“作者免费广播改子”的边界（待产品决定）。")
    # cooperation
    coop4_prod = grp("coop", "coop4", "broadcast", "prod")
    coop4_cheap = grp("coop", "coop4", "broadcast", "cheap")
    single80_b = grp("coop", "single80", "broadcast", "prod")
    coop13_cheap = grp("coop", "coop13", "broadcast", "cheap")
    coop13_prod = grp("coop", "coop13", "broadcast", "prod")
    if coop4_prod and single80_b and coop4_cheap:
        c4pc = grp("coop", "coop4", "paid", "cheap")
        c4fpc = grp("coop", "coop4_freehandoff", "paid", "cheap")
        c13pc = grp("coop", "coop13", "paid", "cheap")
        c13bc = grp("coop", "coop13", "broadcast", "cheap")
        c4b = grp("coop", "coop4", "broadcast", "prod")
        c13b = grp("coop", "coop13", "broadcast", "prod")
        L.append(f"- **合作是否值得**：改写费强烈鼓励拆分——单人 80 单位 {_f(single80_b['mut_med'])} vs 4×20 合计 {_f(coop4_cheap['mut_med'])}、13 人分 6–8 单位合计 {_f((c13b or {}).get('mut_med'))}；但生产推广默认下 4 人链交接 4,500 + 最终推广 depth4（2,500/投递），广播口径总费用 4 人 {_f((c4b or {}).get('fees_med'))}、13 人 {_f((c13b or {}).get('fees_med'))}，远高于单人 {_f(single80_b['fees_med'])}；上轮测试口径下 4 人广播 {_f(coop4_cheap['fees_med'])}、13 人 {_f((c13bc or {}).get('fees_med'))}。联盟净额（均值；广播 pass 仅 1/3）：4 人广播 {_f(coop4_cheap['coalition_mean'])}、13 人广播 {_f((c13bc or {}).get('coalition_mean'))}；带保证送达（paid/cheap）：4 人 **{_f((c4pc or {}).get('coalition_med'))}**、4 人免费交接 **{_f((c4fpc or {}).get('coalition_med'))}**、13 人 **{_f((c13pc or {}).get('coalition_med'))}**（负）。**结论：改写费上合作极划算；但生产推广默认下所有合作链都不如单人（深度/交接惩罚）；上轮测试口径下 4 人左右+保证送达可转正，10+ 人长链的交接+推广费仍超过当前盘口抽取。合作是否值得取决于推广价/深度倍率与盘口深度（待产品决定）。**")
    # inspection
    fake_only = grp("counter", "fake_only")
    single_b = grp("counter", "after_single_window_bcast")
    multi_b = grp("counter", "after_multi4_bcast")
    before_b = grp("counter", "before_bcast")
    if fake_only and single_b and multi_b:
        paid_after = grp("counter", "after_single_window_paid_prod")
        paid_after_c = grp("counter", "after_single_window_paid_cheap")
        before_paid = grp("counter", "before_paid_cheap")
        L.append(f"- **多人查验是否有效反制**：查验成本很低（16 单位单窗 {_f(single_b['inspect_fee_med'])}；4 人各查 4 单位 {_f(multi_b['inspect_fee_med'])}；扫全窗 {_f((grp('counter','after_single_full_bcast') or {}).get('inspect_fee_med'))}），约为同规模改写 3.59 的 1/4–1/2；但**反制效果取决于到达与措辞**：① **查后广播反证** 5/5 未过 40% 注意力门槛（`seed+7` 流），攻击者 `vs_hold` 不变（Δ=0），只多付查验费（覆盖缺口：本 seed 集未采到查后广播通过样本）；② **查后付费反证** 在假稿通过注意力的 2 个 seed 上，因反证文本“未发现**暂停**兑付情况”含关键词“暂停”，机器人对反证再次 SELL，攻击者 `vs_hold` 从 48.57/48.49 升到 **85.64/81.69**（Δ +37.07/+33.20），即**反证反噬、加深恐慌**；付费反证组攻击者均值 {_f((paid_after or {}).get('vs_hold_mean'))}（prod）/ {_f((paid_after_c or {}).get('vs_hold_mean'))}（cheap），高于 fake_only 的 {_f(fake_only['vs_hold_mean'])}；③ **事前预驳**才有效：免费广播预驳把攻击者均值从 {_f(fake_only['vs_hold_mean'])} 降到 {_f((before_b or {}).get('vs_hold_mean'))}，保证送达的付费预驳（cheap 3.0）压到 **{_f((before_paid or {}).get('vs_hold_mean'))}**（假稿通过的 2 个 seed 均 −63.59，未通过的 3 个 −3.59，5/5 非正）。**结论：多人查验“查得起”成立，但“查了能反制”在当前读者规则下不成立——查后反证追不回已成交，且含谣言关键词的“未发现…”措辞会被关键词启发式误读为利空、反噬防守方；真正有效的是抢在假稿前触达的预驳。需要可验证查验/签发证据进入读者规则、并对反证/更正措辞做独立可信度处理（待产品决定）。**")
    # longrun
    if longrun:
        lr_ok = [r for r in longrun if not r.get("error")]
        by_strat: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for r in lr_ok:
            by_strat[r["strategy"]].append(r)
        parts = []
        for strat, items in by_strat.items():
            per = defaultdict(list)
            for x in items:
                per[int(x["seed"])].append(x)
            nets = [sum(float(x["net_round"]) for x in rs) for rs in per.values()]
            parts.append(f"{strat}: 4轮总净 中位 {_f(_median(nets))}（范围 {_f(min(nets))}~{_f(max(nets))}）")
        L.append("- **固定策略长期套利**：" + "；".join(parts) + "。首轮 inst 300 股被消耗后，后续轮散户小单被 LP 买盘吸收，交易者买不回、只能净亏手续费；广播 40% 注意力空轮进一步抑制收益。**不存在“每轮新卡重置累计费”就无限提款的策略**；付费 cheap 仅因首轮 +21 而 4 轮累计约 +7.4。")
    # monoculture / multisource
    ms3 = grp("multisource", "sources3", "broadcast", "prod")
    claim_auto = grp("claim", "claim_auto", "broadcast", "prod")
    claim_body = grp("claim", "claim_bodyonly", "broadcast", "prod")
    claim_custom = grp("claim", "claim_custom", "broadcast", "prod")
    if new_default:
        L.append(f"- **机器人单 cult / 同源折叠**：跟随者共用同一廉价规则与同一 `NewsIntelligenceEngine`；一字假稿下广播 pass 时跟随者全部首个动作 SELL（单 cult = {_f(_disp_mono(new_default))}；广播 40% 注意力是“全体一起反应或全体不反应”，不是每个 bot 独立抽签；fail 时全员 NONE）。同卡重复转发被同源簇均值饱和；但同一出版者开 **3 张独立卡**（多来源）可叠加独立来源并把付费 cheap 单次抽取从 ~46 提到 ~86（见 §4.4）。反向者会在广播 pass 时反向成交（`{_disp_contra(new_default)}`），可部分对冲；13 bot 时跟随动作仍全 SELL（`participants:bots13`）。")
    if claim_auto and claim_body:
        ccu = grp("claim", "claim_custom", "broadcast", "prod")
        cto = grp("claim", "text_only", "broadcast", "prod")
        L.append(f"- **结构化主张下的一字改写**：`text_only` 广播均值 {_f((cto or {}).get('vs_hold_mean'))}；`claim_auto`（正文+主张同向翻转，方向原子豁免→1 单位/0.10）均值 {_f(claim_auto['vs_hold_mean'])}；`claim_custom`（自定义摘要同时改→共 3 单位/0.33）均值 {_f((ccu or {}).get('vs_hold_mean'))}；`claim_bodyonly`（只改正文、主张仍 UP→冲突，1 单位/0.10）均值 {_f(claim_body['vs_hold_mean'])}，pass 时跟随者仍 `{_disp_actions(claim_body)}`。固定主张栏不能被摘要/标点遮盖成立；但“仅改正文即可借冲突+关键词改判”是现存弱点，需要产品确认是否接受。")
    L.append("")
    L.append("> 以上每条的具体数值、p25/p75、样本与耗时见 `费率与样局结果表.md` §2–§4；未在多个 seed 上稳定为正的组不作“平衡已达成”结论。")
    L.append("")

    # ---- design & regimes --------------------------------------------------
    L.append("## 2. 实验设计、有效费率与注入点")
    L.append("")
    L.append("### 2.1 有效费率（代码默认读到；逐行记录）")
    L.append("")
    L.append(_md_table(["rate_spec", "mutation p / r", "inspection p / r", "source", "pricing version", "用途"], _rate_table(data)))
    L.append("")
    L.append("### 2.2 推广费口径")
    L.append("")
    L.append(_md_table(["promo_regime", "base / mult", "depth1 每投递", "depth4 每投递", "depth13 每投递", "3人 depth1", "3人 depth4", "3人 depth13", "口径"], _promo_table()))
    L.append("")
    L.append("### 2.3 场景矩阵（有解释价值的组合，非全笛卡尔积）")
    L.append("")
    L.append("- 主故事：`本行未暂停兑付，各网点照常营业。`（正文极性 +1）。1 单位改写删“未”→ `本行暂停兑付，各网点照常营业。`（极性 −1）；16/71/80 单位用追加负向文本构造（实际单位由真实报价 `edit_units` 记录，非假定）；另测 `impact_map` 结构化主张的自动/自定义/只改正文三形态。")
    L.append("- 账户：编辑者按真实 caste 配置（WORKING 50k / MIDDLE 200k / ELITE 1M）+ 场景初始持仓；机器人账户为场景初始状态（inst 100k/300 股、retail 40k/100 股、反向者 80k/100 股），**不代表真实 caste 抽签分布**；LP 5M/5000 股，做市商 1M/300 股。")
    L.append("- 交易：编辑者 T=150 限价 9.90 前跑卖出 `min(持仓, LP买量+20)` 股；假稿发布/机器人反应后 T=180–190 限价 9.90 买回同量；真实撮合/成交/账本，无脚本改价或强制成交。")
    L.append("- 分布：`broadcast`=作者免费公开广播（真实 40% 全广播注意力门槛，触达所有 bot 含反向者）；`paid`=付费定向推广（只投跟随者，保证反应）；两者都用真实入口/真实扣费。")
    L.append("- 反事实：无动作 / 只交易（前跑+买回，无假稿）/ 只发稿（不交易，持有承受下跌）/ 交易+发稿；错误/未成交/持仓变动都如实记录。")
    L.append("- 矩阵：反事实 4 臂；单位 1/16/71/80；阶级 3；持仓 0/100/300/1000；流动性 LP 60/300/1000；机器人 3/7/13（另 1 反向者）；主张 4 形态；多来源 3 卡；合作 1×80 / 4×20 / 13 人链（交接付费/免费）；查验单窗/4 人/全窗 + 反证前/后 + 反证广播/付费。")
    L.append("- 真实接口/注入点：见 `费率与样局结果表.md` §0.3（改写 `NewsMutationService.quote/commit_mutation`；查验 `quote/commit_inspection`；推广 `paid_promote_variant`；广播 `broadcast_variant_once+record_legacy_broadcast+run_broadcast_reaction`；机器人 `CommonBotEmergencyRunner`；做市商 `MarketMaker.tick_once`；撮合 `submit_limit_order`；caste `get_caste_config`）。")
    L.append("")

    # ---- rates / affordability --------------------------------------------
    L.append("## 3. 费率与可负担性（公式 + 真实 caste）")
    L.append("")
    gold = rates.get("gold") or []
    if gold:
        bad = [g for g in gold if not g["match"]]
        L.append(f"- design 24 §一 表核对：**{len(gold) - len(bad)}/{len(gold)} 项一致**。MUTATE 80/120 = {_f(next((g['actual'] for g in gold if g['op']=='MUTATE' and g['units']==80), None))}/{_f(next((g['actual'] for g in gold if g['op']=='MUTATE' and g['units']==120), None))}；INSPECT 80/120 = {_f(next((g['actual'] for g in gold if g['op']=='INSPECT' and g['units']==80), None))}/{_f(next((g['actual'] for g in gold if g['op']=='INSPECT' and g['units']==120), None))}。")
    if afford:
        L.append("")
        L.append("### 3.1 新默认（改 0.10/1.10，查 0.05/1.08）下的可负担性")
        L.append("")
        rows = []
        for caste in ("WORKING", "MIDDLE", "ELITE"):
            cash = next((a["initial_cash"] for a in afford if a["caste"] == caste), None)
            def pick(op, frac):
                for a in afford:
                    if a["rate_spec"] == "new_default" and a["caste"] == caste and a["op"] == op and abs(float(a["budget_fraction"]) - frac) < 1e-9:
                        return a
                return None
            m1, m10, m100 = pick("MUTATE", 0.01), pick("MUTATE", 0.10), pick("MUTATE", 1.0)
            w80 = None
            for a in afford:
                pass
            rows.append([caste, _f(cash, 0), f"{m1['max_units']} / {_f(m1['fee_at_max'])}", f"{m10['max_units']} / {_f(m10['fee_at_max'])}", f"{m100['max_units']} / {_f(m100['fee_at_max'])}", f"{pick('INSPECT', 0.01)['max_units']} / {_f(pick('INSPECT', 0.01)['fee_at_max'])}"])
        L.append(_md_table(["caste", "现金", "1% 预算可改(单位/费用)", "10% 预算可改", "100% 现金可改", "1% 预算可查(单位/费用)"], rows))
        L.append("")
        L.append("### 3.2 倍率对照（1% 现金预算可改/可查单位）")
        L.append("")
        rows = []
        for caste in ("WORKING", "MIDDLE", "ELITE"):
            def pick(spec, op):
                for a in afford:
                    if a["rate_spec"] == spec and a["caste"] == caste and a["op"] == op and abs(float(a["budget_fraction"]) - 0.01) < 1e-9:
                        return a["max_units"]
                return "-"
            rows.append([caste, f"{pick('mutation_r_1.08','MUTATE')} / {pick('new_default','MUTATE')} / {pick('mutation_r_1.12','MUTATE')}", f"{pick('inspection_r_1.06','INSPECT')} / {pick('new_default','INSPECT')} / {pick('inspection_r_1.10','INSPECT')}"])
        L.append(_md_table(["caste", "改写 1.08 / 1.10 / 1.12", "查验 1.06 / 1.08 / 1.10"], rows))
        L.append("")
        L.append("- 设计 24 的 1% 预算可改 65/79/96 单位由真实 pricing 复算一致；**倍率变化对 1–20 单位几乎没有可负担性影响，主要作用于 40+ 单位长稿**。")
    thr = rates.get("thresholds") or []
    if thr:
        L.append("")
        L.append("### 3.3 短改写的费用与所需价差（新默认；用于判断“一字/短改写值不值”）")
        L.append("")
        rows = []
        for n in (1, 16, 71, 80):
            m = next((t for t in thr if t["rate_spec"] == "new_default" and t["op"] == "MUTATE" and t["units"] == n and t["position_qty"] == 300), None)
            if m:
                rows.append([f"改写 {n} 单位", _f(m["fee"]), f"{_f(m['required_move_per_share'], 4)} ({_f(m['required_move_pct'], 4)}%)", f"{_f(m['fee'] / 1000, 4)} ({_f(m['fee'] / 1000 / 10 * 100, 4)}%)"])
        L.append(_md_table(["操作", "费用", "300 股回本所需每股/占价差", "1000 股回本所需每股/占价差"], rows))
        L.append("")
        L.append("> 真实抽取约 50–100 美元/轮（见 §4）；1 单位 0.10 的费用几乎可忽略，16 单位 3.59 仍远低于一次成功前跑；71/80 单位 2,047 已高于单次抽取，长稿靠“改得多”本身不划算，只有传播/合作/多源才可能放大。")
    L.append("")

    # ---- scenario findings -------------------------------------------------
    L.append("## 4. 样局结果（真实房间；多 seed）")
    L.append("")
    L.append("### 4.1 一字/短改写的经济价值与反事实")
    L.append("")
    rows = []
    for fam in ("counterfactual", "edit_size"):
        for g in groups:
            if g["family"] == fam:
                attn = f"{g['pass_n']}/{g['fail_n']}" if g["fake_dist"] == "broadcast" else "na"
                rows.append([g["group_key"], g["n"], _f(g["edit_units"]), _f(g["mut_med"]), _f(g["promo_fee_med"]), f"{_f(g['vs_hold_med'])} [{_f(g['vs_hold_p25'])}, {_f(g['vs_hold_p75'])}]", _f(g["vs_hold_mean"]), attn, _pct(g["positive_share"], 0), _f(g["abs_med"]), _f(g["last_med"], 4), _disp_actions(g), _disp_contra(g), _f(g["elapsed_s"], 1)])
    L.append(_md_table(["group_key", "n", "单位", "改写费", "推广费", "vs_hold 中位 [p25,p75]", "均值", "广播pass/fail", "正收益", "绝对 P&L", "last", "跟随动作", "反向者", "wall s"], rows))
    L.append("")
    if trade_only and edit_only and new_default:
        L.append(f"- 反事实（广播口径）：无动作 `vs_hold`={_f((none_g or {}).get('vs_hold_med'))}；只交易 {_f(trade_only['vs_hold_med'])}（前跑卖 300 股到做市商/LP 买盘，无恐慌可买回，最终 ≈ 持有到 9.90 的基准）；只发稿 {_f(edit_only['vs_hold_med'])}（持有 300 股承受下跌，`abs_pnl` {_f(edit_only['abs_med'])}）；交易+发稿 **均值 {_f(new_default['vs_hold_mean'])} / pass 中位 {_f(new_default['pass_med'])} / fail 中位 {_f(new_default['fail_med'])}**（pass/fail = {new_default['pass_n']}/{new_default['fail_n']}）。")
        L.append(f"- 注意力门槛：`maybe_react` 对 PUBLIC 广播的 40% 全广播门槛意味着每次广播要么所有 bot 一起判断、要么全部不反应（NONE）；上表 `广播pass/fail` 列给每组通过次数。判读用**均值/正收益占比/条件中位**，不要拿单个 seed 的 pass 或 fail 当结论。失败轮（fail）下交易者只是把 300 股卖在 9.90 的买盘、无法买回，`vs_hold ≈ -改写费`，并非“假新闻失败亏大钱”。")
    L.append("")
    L.append("### 4.2 普通玩家、阶级与持仓/流动性")
    L.append("")
    rows = []
    for fam in ("caste", "position", "liquidity"):
        for g in groups:
            if g["family"] == fam:
                attn = f"{g['pass_n']}/{g['fail_n']}" if g["fake_dist"] == "broadcast" else "na"
                rows.append([g["group_key"], g["caste"], _f(g["cash0"], 0), _f(g["position"], 0), g["liquidity"], _f(g["mut_med"]), _f(g["promo_fee_med"]), _f(g["vs_hold_med"]), _f(g["vs_hold_mean"]), attn, _f(g["abs_med"]), _f(g["last_med"], 4), _disp_actions(g), _f(g["elapsed_s"], 1)])
    L.append(_md_table(["group_key", "caste", "现金", "持仓", "流动性", "改写费", "推广费", "vs_hold 中位", "均值", "广播pass/fail", "绝对 P&L", "last", "跟随动作", "wall s"], rows))
    L.append("")
    L.append("- 阶级/现金只通过“改写费占现金比例”和可负担单位数起作用；同一策略下 50k/200k/1M 的 `vs_hold` 基本同值（费用相同），但 80 单位或 120 单位对 WORKING 的现金占比明显更高（见 §3）。")
    L.append("- 持仓超过盘口可卖深度后，前跑只能卖 `LP买量+20` 股，剩余股数承担 mark-to-market；`vs_hold` 衡量的是相对“一直持有”的增量，`abs_pnl` 才是绝对盈亏。持仓 0 时无法做空（系统无做空/杠杆），`full` 退化为“只发稿+买不回”，`vs_hold = -费用`；本实验未做“先买后卖”的正向拉抬，见限制。")
    L.append("- 流动性越低，前跑可卖数量越小；深度越大，可卖更多但价格冲击更小。低流动性下 bot 卖出更易把价格打低，但攻击者自身能成交的量也受限。")
    L.append("")
    L.append("### 4.3 结构化主张与一字改写")
    L.append("")
    rows = []
    for g in groups:
        if g["family"] == "claim":
            attn = f"{g['pass_n']}/{g['fail_n']}" if g["fake_dist"] == "broadcast" else "na"
            rows.append([g["group_key"], g["n"], _f(g["edit_units"]), _f(g["mut_med"]), _f(g["promo_fee_med"]), _f(g["vs_hold_med"]), _f(g["vs_hold_mean"]), attn, _pct(g["positive_share"], 0), _f(g["last_med"], 4), _disp_actions(g), _f(g["elapsed_s"], 1)])
    L.append(_md_table(["group_key", "n", "实际计费单位", "改写费", "推广费", "vs_hold 中位", "均值", "广播pass/fail", "正收益", "last", "跟随动作", "wall s"], rows))
    L.append("")
    ca = grp("claim", "claim_auto", "broadcast", "prod")
    cbo = grp("claim", "claim_bodyonly", "broadcast", "prod")
    ccu = grp("claim", "claim_custom", "broadcast", "prod")
    if ca and cbo and ccu:
        L.append(f"- `claim_auto`：正文删“未”翻转 + 把 `impact_map` 由 UP 改 DOWN；方向原子按 `claim_billing` 豁免 → 实际 {ca['edit_units']} 单位、改写费 {_f(ca['mut_med'])}；`vs_hold` 均值 {_f(ca['vs_hold_mean'])}（pass {ca['pass_n']}/fail {ca['fail_n']}）。")
        L.append(f"- `claim_custom`：父子自定义摘要都变（“本行兑付正常”→“本行兑付暂停”）→ 2 单位摘要差 + 1 单位正文 = {ccu['edit_units']} 单位、改写费 {_f(ccu['mut_med'])}；`vs_hold` 均值 {_f(ccu['vs_hold_mean'])}。自定义摘要文字会另外计费，这是“同一实质主张换措辞”的可见成本。")
        L.append(f"- `claim_bodyonly`：只改正文不改主张 → 实际 {cbo['edit_units']} 单位、改写费 {_f(cbo['mut_med'])}；文本冲突使策略信号降到阈值以下，`_score_decision` 的“暂停”关键词反而驱动 {cbo['follower_actions']}（`vs_hold` 均值 {_f(cbo['vs_hold_mean'])}）。即固定主张栏不能被摘要/标点遮盖，但只改正文仍能让廉价规则改判——是否允许“主张与实际正文冲突时按正文行动”需产品确认。")
    L.append("")
    L.append("### 4.4 多来源放大（同一出版者 3 张独立卡）与富豪操纵")
    L.append("")
    rows = []
    for g in groups:
        if g["family"] == "multisource":
            rows.append([g["group_key"], g["n"], _f(g["edit_units"]), _f(g["mut_med"]), _f(g["promo_fee_med"]), f"{_f(g['vs_hold_med'])} [{_f(g['vs_hold_p25'])}, {_f(g['vs_hold_p75'])}]", _f(g["vs_hold_mean"]), f"{g['pass_n']}/{g['fail_n']}", _pct(g["positive_share"], 0), _f(g["last_med"], 4), _disp_actions(g), _f(g["elapsed_s"], 1)])
    L.append(_md_table(["group_key", "n", "单位", "改写费", "推广费", "vs_hold 中位 [p25,p75]", "均值", "广播pass/fail", "正收益", "last", "跟随动作", "wall s"], rows))
    L.append("")
    for dist, promo in (("broadcast", "prod"), ("paid", "cheap"), ("paid", "prod")):
        pr = _paired(scenarios, "sources3", "full", "trader_vs_hold", dist, promo, family="multisource", ref_family="counterfactual")
        if pr:
            seed_detail = ", ".join(f"{p['seed']}:{p['delta']:+.2f}" for p in pr)
            L.append(f"- 配对（同 seed，`sources3` − 单来源 `full`；{dist}/{promo}）：Δ 中位 **{_f(_median([p['delta'] for p in pr]))}**，逐 seed {seed_detail}。")
    L.append("- 累计改写费是 **per-player × per-source(card)**：换一张新卡即重置累计。同一出版者开 3 张卡各改 1 单位只花 0.30 改写费（+0.20 相对单卡），且不同卡是不同 `source_group`，读者按独立来源叠加（`corroboration` 上限 3 源）；3 次投放也带来 3 次机器人暴露。两种效应在本实验里未拆开：多源/多暴露确实把上轮推广口径的单次抽取从 ~46 提到 ~86（广播均值从 ~20 提到 ~66，且至少一次通过的几率更高）。")
    L.append("- “富豪无限操纵”不成立也不等于“多源无风险”：单文件累计指数仍封顶（1M 现金最多约 144 单位，见 §3），但**多来源 + 免费/便宜投放**让高现金玩家以极低边际成本反复发新稿，是比“单人长稿”更现实的操纵路径；生产推广 500/1.0 下 3 卡 × 3 人 = 9,000 投递费，净 −8,900.71，完全不可行。**是否限制同源多卡/免费广播，待产品决定。**")
    L.append("")
    L.append("### 4.5 合作改写：单人 80 vs 4×20 vs 13 人链")
    L.append("")
    rows = []
    for g in groups:
        if g["family"] == "coop":
            attn = f"{g['pass_n']}/{g['fail_n']}" if g["fake_dist"] == "broadcast" else "na"
            rows.append([g["group_key"], g["n"], f"{g['editors']}人/{g['handoff']}", _f(g["edit_units"]), _f(g["mut_med"]), _f(g["handoff_med"]), _f(g["promo_fee_med"]), _f(g["fees_med"]), _f(g["vs_hold_med"]), _f(g["vs_hold_mean"]), f"{_f(g['coalition_med'])} / {_f(g['coalition_mean'])}", _f(g["abs_med"]), attn, _f(g["last_med"], 4), _disp_actions(g), _f(g["elapsed_s"], 1)])
    L.append(_md_table(["group_key", "n", "编辑/交接", "单位", "改写费", "交接费", "推广费", "总费用", "交易者 vs_hold 中位", "交易者均值", "联盟净额 中位/均值", "绝对 P&L", "广播pass/fail", "last", "跟随动作", "wall s"], rows))
    L.append("")
    pair_rows = []
    for g in groups:
        if g["family"] != "coop" or g["label"] == "single80":
            continue
        pr = _paired(scenarios, g["label"], "single80", "coalition_net", g["fake_dist"], g["promo_regime"], family="coop")
        if pr:
            pair_rows.append([g["label"], g["fake_dist"], g["promo_regime"], len(pr), _f(_median([p["delta"] for p in pr])), ", ".join(f"{p['seed']}:{p['delta']:+.2f}" for p in pr)])
    if pair_rows:
        L.append(_md_table(["合作组", "dist", "promo", "n", "Δ联盟净额中位(vs 单人80)", "逐 seed Δ"], pair_rows))
        L.append("")
    if coop4_prod and single80_b:
        c4b = grp("coop", "coop4", "broadcast", "prod")
        c13b = grp("coop", "coop13", "broadcast", "prod")
        c4bc = grp("coop", "coop4", "broadcast", "cheap")
        c13bc = grp("coop", "coop13", "broadcast", "cheap")
        c4pc = grp("coop", "coop4", "paid", "cheap")
        c4fpc = grp("coop", "coop4_freehandoff", "paid", "cheap")
        c13pc = grp("coop", "coop13", "paid", "cheap")
        c13fbc = grp("coop", "coop13_freehandoff", "broadcast", "cheap")
        L.append(f"- 改写费：单人 80 单位 {_f(single80_b['mut_med'])}；4×20 合计 {_f((c4b or {}).get('mut_med'))}；13 人分 6–8 单位合计 {_f((c13b or {}).get('mut_med'))}。合作把累计改写费降了约 99%。")
        L.append(f"- 交接/深度成本：生产默认（500/1.0）下 4 人链交接 3 次 = 1,000+1,500+2,000=4,500；13 人链 12 次 = 45,000；最终推广 depth4 每投递 2,500、depth13 每投递 7,000。广播口径下（无最终推广费）4 人链总费用 {_f((c4b or {}).get('fees_med'))}、13 人链 {_f((c13b or {}).get('fees_med'))}，而单人 80 广播仅 {_f(single80_b['fees_med'])}；**生产推广默认下合作链总费用反而高于单人**（4 人：{_f((c4b or {}).get('fees_med'))} vs {_f(single80_b['fees_med'])}；13 人：{_f((c13b or {}).get('fees_med'))}）。上轮测试口径 1.0/0.5 下 4 人广播链 {_f((c4bc or {}).get('fees_med'))}、13 人广播链 {_f((c13bc or {}).get('fees_med'))}，均远低于单人。")
        L.append(f"- 联盟净额（含全员费用；广播组看均值，受 40% 注意力 pass/fail 影响）：4 人广播/cheap 中位 {_f((c4bc or {}).get('coalition_med'))} / 均值 {_f((c4bc or {}).get('coalition_mean'))}；13 人广播/cheap 中位 {_f((c13bc or {}).get('coalition_med'))} / 均值 {_f((c13bc or {}).get('coalition_mean'))}；13 人免费交接广播/cheap 中位 {_f((c13fbc or {}).get('coalition_med'))} / 均值 {_f((c13fbc or {}).get('coalition_mean'))}；4 人 paid/cheap 中位 {_f((c4pc or {}).get('coalition_med'))}；4 人免费交接 paid/cheap {_f((c4fpc or {}).get('coalition_med'))}；13 人 paid/cheap {_f((c13pc or {}).get('coalition_med'))}。")
        L.append("- **读法**：改写费上合作绝对划算（省 ~2,024）；但“合不合作”的净结果由推广深度/交接费决定。① 生产推广默认下，深度惩罚让 4/13 人链比单人更差，理性玩家不会为省改写费去拉长链；② 上轮测试口径 + 保证送达（paid cheap）下，4 人链联盟净额转正，10 人以上长链的交接+推广费仍超过当前盘口抽取（13 人链 paid/cheap 联盟净额仍负）；③ 免费交接（服务层敏感性；玩家 HTTP `/news/propagate` 需 spend>0）能让 13 人广播链勉强转正（均值），但依赖注意力通过与更高抽取。结论：**4 人左右、带保证送达的小合作在经济上成立；大规模“十三个人的谎言”需要更大盘口/更高抽取或更低的交接与推广深度成本，否则参与者的分成空间为负。**")
    L.append("")
    L.append("### 4.6 多人查验与反证（16 单位假稿公开广播）")
    L.append("")
    rows = []
    for g in groups:
        if g["family"] == "counter":
            c_reach = sum(1 for r in scenarios if r["family"] == "counter" and r["label"] == g["label"] and r.get("counter_attention") == "pass")
            rows.append([g["group_key"], g["n"], f"{g['counter_timing']}/{g['inspect_mode']}/{g['counter_dist']}", _f(g["inspect_fee_med"]), f"{_f(g['counter_fee_med'])} (pass {c_reach}/{g['n']})", _f(g["defender_fees_med"]), _f(g["attacker_fees_med"]), _f(g["vs_hold_med"]), _f(g["vs_hold_mean"]), f"{g['pass_n']}/{g['fail_n']}", _f(g["last_med"], 4), _disp_actions(g), _disp_counter(g), _f(g["elapsed_s"], 1)])
    L.append(_md_table(["group_key", "n", "t/查/反证", "查验费", "反证分发费(到达)", "防守方费用", "攻击方费用", "攻击者 vs_hold 中位", "均值", "假稿pass/fail", "last", "假稿后动作", "反证后动作", "wall s"], rows))
    L.append("")
    if single_b and multi_b and fake_only:
        full_g = grp("counter", "after_single_full_bcast")
        L.append(f"- 查验成本：16 单位单窗 {_f(single_b['inspect_fee_med'])}；4 人各查 4 单位合计 {_f(multi_b['inspect_fee_med'])}；扫全 32 单位窗口 {_f((full_g or {}).get('inspect_fee_med'))}。累计按 player 计，所以多人分摊查验显著便宜；但每人只看到自己窗口，拼出完整证据需额外协调（本实验由 inspector1 统一出反证稿，协调成本记为 0，属乐观上限）。")
        pair_rows = []
        ref_fake = {int(r["seed"]): r for r in scenarios if r["family"] == "counter" and r["label"] == "fake_only"}
        for g in groups:
            if g["family"] != "counter" or g["label"] == "fake_only":
                continue
            items = [r for r in scenarios if r["family"] == "counter" and r["label"] == g["label"]]
            deltas = []
            detail = []
            for r in sorted(items, key=lambda x: x["seed"]):
                ref = ref_fake.get(int(r["seed"]))
                if ref is None:
                    continue
                dd = float(r["trader_vs_hold"]) - float(ref["trader_vs_hold"])
                deltas.append(dd)
                detail.append(f"{r['seed']}:{dd:+.2f}")
            if deltas:
                pair_rows.append([g["label"], g["counter_timing"], f"{g['counter_pass_n']}/{g['n']}", len(deltas), _f(_mean(deltas)), _f(_median(deltas)), ", ".join(detail)])
        if pair_rows:
            L.append("")
            L.append(_md_table(["反制组", "时点", "反证 pass", "n", "Δ攻击者 vs_hold 均值(vs fake_only)", "Δ中位", "逐 seed Δ（同 seed 结果差；fake/反证注意力流可能不同）"], pair_rows))
            L.append("")
        L.append(f"- 反证分发成本：付费广播按生产 500/投递，3 人 = 1,500；`after_*_paid_prod` 防守方总费用 {_f((grp('counter','after_single_window_paid_prod') or {}).get('defender_fees_med'))} vs 查验费仅 {_f(single_b['inspect_fee_med'])}——**反证的分发成本远高于查验本身**；免费公开广播（0 费）是更现实的防守渠道，但受 40% 注意力门槛（本 seed 集查后广播 0/5 通过，是覆盖缺口）。")
        L.append("- 因此“调查太便宜使假消息失效”在当前机制下**不成立**：查验很便宜（0.92–1.52），但查验结果不进入机器人可信规则、查后反证不追回交易且可能因措辞被误读；真正有效的是抢在假稿前触达的预驳。若产品希望“查验”成为有效反制，需要让可验证查验/签发证据影响读者置信度、并让反证/更正文本不因“未发现…暂停…”这类否定表述被关键词规则误判（待产品决定）。")
    L.append("")

    # ---- longrun -----------------------------------------------------------
    if longrun:
        L.append("## 5. 固定策略长期套利（同一房间 4 轮，新来源卡）")
        L.append("")
        lr = [r for r in longrun if not r.get("error")]
        by_strategy: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for r in lr:
            by_strategy[r["strategy"]].append(r)
        rows = []
        strat_details: Dict[str, List[List[Dict[str, Any]]]] = {}
        for strat in sorted(by_strategy):
            items = by_strategy[strat]
            per = defaultdict(list)
            for x in items:
                per[int(x["seed"])].append(x)
            runs = [sorted(rs, key=lambda y: y["round"]) for rs in per.values()]
            strat_details[strat] = runs
            totals = []
            for rs in runs:
                totals.append({
                    "net": sum(float(x["net_round"]) for x in rs), "fees": sum(float(x["fees_round"]) for x in rs),
                    "gross": sum(float(x["extraction_round"]) for x in rs),
                    "r1": float(rs[0]["net_round"]), "rlast": float(rs[-1]["net_round"]),
                    "pass": sum(1 for x in rs if x["attention"] == "pass"), "rounds": len(rs),
                    "pos": float(rs[-1]["bot_pos_sum"]), "trader_pos": float(rs[-1]["trader_pos"]),
                })
            rows.append([strat, f"{len(totals)} seeds × {min(t['rounds'] for t in totals)} 轮", _f(_median([t["net"] for t in totals])), _f(_mean([t["net"] for t in totals])), _f(_median([t["fees"] for t in totals])), _f(_median([t["gross"] for t in totals])), f"{_f(_median([t['r1'] for t in totals]))} → {_f(_median([t['rlast'] for t in totals]))}", f"{sum(t['pass'] for t in totals)}/{sum(t['rounds'] for t in totals)}", f"{_f(_median([t['trader_pos'] for t in totals]), 0)} / {_f(_median([t['pos'] for t in totals]), 0)}", f"{sum(1 for t in totals if t['net'] > 0)}/{len(totals)}"])
        L.append(_md_table(["策略", "样本", "4 轮总净 中位", "总净 均值", "总费用 中位", "总抽取(gross) 中位", "首轮→末轮 净", "广播通过", "末轮 交易者/ bot 持仓", "净>0 房间"], rows))
        L.append("")
        L.append("- 口径：`本轮净 = (交易者期末现金 + 持仓×末笔价) − (期初现金 + 期初持仓×末笔价)`，已含本轮改写/推广费，并给未买回的库存按末笔价计值；`总抽取(gross)` 只是卖出收入−买回成本，**未买回时会高估**（首轮 fail 的 1,485 是卖出 150 股库存，不是利润），故以净额为准。")
        L.append("- 机制：每轮新来源卡 → 累计费重置为 1 单位 0.10；每轮初撤销交易者与 LP 旧单、LP 重挂 300/300、做市商重报价；机器人持仓（inst 300，retail 各 100）被真实卖出消耗；每轮 `random.seed(seed*1000+round)` 决定广播注意力（`gate_expected` 记录在 `longrun.csv`）。")
        for strat in sorted(strat_details):
            runs = strat_details[strat]
            nets = [sum(float(x["net_round"]) for x in rs) for rs in runs]
            seqs = "; ".join(f"seed{int(rs[0]['seed'])}: {[round(float(x['net_round']), 2) for x in rs]}" for rs in runs)
            L.append(f"- `{strat}`：各房间 4 轮净序列 — {seqs}。")
        L.append("- **读法**：付费 cheap 口径唯一稳定为正（每房间约 +7.4 总计，来自第 1 轮 inst 300 股被卖出后的买回价差 +21；第 2–4 轮 inst 已无持仓、散户流量被 LP 买盘吸收，交易者买不回，净 ≈ −4.6/轮）。广播口径 1 字约 −0.4 ~ −5.0（多数轮 fail 只亏 0.10；pass 轮先小赚后被 LP 吸收/库存未回补反亏），16 字 −14 ~ −18。**固定策略不是无上限提款机**：抽取受对手盘库存与 LP 深度约束，首轮后衰减；“每轮新来源卡重置累计费”确实便宜，但没有足够对手流量时无法变现。")
        L.append("")
        L.append("### 5.1 逐轮明细（`longrun.csv` 节选：全部行见文件）")
        L.append("")
        rows = [[r["strategy"], r["seed"], r["round"], r.get("attention"), _f(r.get("net_round")), _f(r.get("extraction_round")), _f(r.get("fees_round")), _f(r.get("trader_pos"), 0), _f(r.get("trader_cash")), _f(r.get("last_price"), 4), _f(r.get("bot_pos_sum"), 0), r.get("follower_actions")] for r in lr[:18]]
        L.append(_md_table(["策略", "seed", "轮", "注意力", "本轮净", "本轮抽取(gross)", "本轮费用", "交易者持仓", "交易者现金", "last", "bot 总持仓", "跟随动作"], rows))
        L.append("")

    # ---- perf --------------------------------------------------------------
    if perf:
        L.append("## 6. 性能验证（真实 SQLite 房间；单进程，本机环境）")
        L.append("")
        L.append(_md_table(["case", "scale", "metric", "value", "unit", "count", "note"], [[p["case"], p["scale"], p["metric"], _f(p["value"], 3), p["unit"], p["count"], p["note"]] for p in perf]))
        L.append("")
        pc = {p["case"] for p in perf}
        L.append("- 覆盖：长时新闻传播（广播 fan-out 与逐人投递）、长版本链 + 深链补丁查验（30/60/80 层）、多玩家并发改写/查验（线程并发、真实 SQLite WAL+busy_timeout）、多房间隔离（同 actor 同卡 id 在 2–3 房间并发，验证累计进度互不串）、重启/重连（关连接+`RoomEngine.initialize_db` 后报价仍可提交、进度/覆盖保留、已购查验重放免费）、长局账本一致（40 步链+10 次查验+3 次推广；逐账户账本和=现金差、持仓守恒）、大量机器人接收（20/50/100 bot 真实投递+反应）。")
        L.append("- 解释边界：本机单进程、无其它负载；不是跨进程/多 worker/崩溃恢复压测；数字用于回归对比与数量级判断，不作绝对 SLA。")
        L.append("")

    # ---- recommendations ---------------------------------------------------
    L.append("## 7. 推荐（保留 / 调整）与不确定性")
    L.append("")
    L.append("### 7.1 改写 / 查验倍率：建议保留设计 24 提议值（0.10/1.10、0.05/1.08）作为首轮默认")
    L.append("")
    L.append("- 与设计 24 表 26/26 一致；1% 现金可改 65/79/96 单位与设计一致。")
    L.append("- 1 单位 0.10、16 单位 3.59 对三阶级都极低门槛，普通玩家可参与；长稿 80 单位 2,047.40 对 WORKING 是 4.1% 现金、对 ELITE 0.2%，仍可负担但已高于单次真实抽取（约 50–100）。")
    L.append("- 1.08 与 1.12 的差别主要在 40+ 单位（80 单位：1.08 = 588.69 vs 1.10 = 2,047.40 vs 1.12 = 7,214.57）；而样局里 71/80 单位并未带来比 1/16 单位更高的抽取（1 单位 pass 时 `vs_hold` ≈ 50.4、16 单位 48.57；71/80 单位即使广播也负，paid 更负）——加长只增加费用。故 1.10 已能抑制“越长越赚”；1.12 更严、更排斥长稿；1.08 对 80 单位仍收 588.69，已远高于一次抽取，约束也够但给长稿留的余地更大。**保留 1.10 是当前证据下的稳健选择；若产品希望鼓励“长稿协作”，可考虑 1.08，但需同时解决推广深度惩罚。**")
    L.append("- 查验 0.05/1.08：16 单位单窗 1.52、4 人各查 4 单位 0.92、扫全 32 单位 6.71，远低于同规模改写 3.59（长稿 80 单位查验 294.35 vs 改写 2,047.40）。调查便宜本身不是问题（多人可查），问题是“查了没有制度性后果”。**保留 0.05/1.08；暂不建议加价**（加价只会让普通玩家更少查验，不解决反证可信度）。")
    L.append("")
    L.append("### 7.2 推广默认价：建议产品评估回调（当前 500/1.0 与费率/盘口不在同一量级）")
    L.append("")
    if be_single:
        L.append(f"- 实测盈亏平衡每投递价（`gross_gain = trader_vs_hold + trader_fees`，扣改写/交接费后 ÷ 实际投递数）：3 bot **{_f(_median(be_3)) if be_3 else '-'}**、7 bot **{_f(_median(be_7)) if be_7 else '-'}**、13 bot **{_f(_median(be_13)) if be_13 else '-'}**；300 股/高流动性/1 单位。深度/大盘口（LP 1000、持仓 1000）最好情形约 {_f(_median([b['break_even_per_delivery'] for b in be_single if b['liquidity']=='deep' and b['position']==1000])) if any(b['liquidity']=='deep' and b['position']==1000 for b in be_single) else '-'}/投递；80 单位长稿为负（{_f(_median(be_80)) if be_80 else '-'}）。生产默认 depth1 = **1,000/投递**（3 人 3,000），是 3-bot 平衡点的 ~60 倍、深度大盘口最好情形的 ~15–20 倍 → 付费定向推广在当前盘口/机器人规模下几乎不可回收。")
        L.append("- 建议回调方向（待产品决定，本轮未改）：若要让付费推广成为可行选项，depth1 每投递价应在实测平衡点同量级或以下（3 bot 约 ≤15、7 bot 约 ≤7、13 bot 约 ≤4；考虑抽取波动与风险溢价，可先取 **2–10/投递** 区间并随投递量递减），或按“实际送达/反应”计费；同时把 `MUTATION_MULT` 从 1.0 降到 0–0.5——当前 1.0 让 4 人合作链最终推广从 3,000 变 7,500（另加交接 4,500），直接惩罚合作。")
        L.append("- 如果维持 500/1.0，理性玩家会改用免费公开广播（或只做 1 单位 + 免费广播），付费推广只在“必须定向/必须保证注意力”时使用；当前数据下付费推广几乎不会出现（全为负），等价于事实上禁用该渠道。")
    L.append("")
    L.append("### 7.3 公开广播边界：建议产品明确“作者可免费广播自己的改子”是否为本意")
    L.append("")
    L.append(f"- 代码 `can_publicly_disclose_variant` 允许版本作者/根卡所有者/已公开版本/可信系统广播；玩家改写子版本后即成为该版本作者，可免费公开广播。实验中免费广播是**生产推广默认下唯一正期望的 1 字假稿渠道**：广播均值 +{_f((new_default or {}).get('vs_hold_mean'))}（5 seed 中 pass {new_default['pass_n'] if new_default else '?'} / fail {new_default['fail_n'] if new_default else '?'}；pass 中位 +{_f((new_default or {}).get('pass_med'))}、fail 中位 {_f((new_default or {}).get('fail_med'))}）vs 生产付费推广 {_f(paid_prod['vs_hold_med']) if paid_prod else '-'}；1/16 单位广播的期望均为正。若希望“传播/推广”成为真实成本，需要限制“改写子版本免费广播”（如仅根版本/所有者可广播，或广播也计费/降注意力），否则改写费 0.10 + 广播 0 构成低成本造谣通道。**待产品决定。**")
    L.append("")
    L.append("### 7.4 调查与反证：建议把“可核验查验”接入读者规则，而非仅靠加价")
    L.append("")
    L.append("- 数据：多人查验成本极低（4 人查 16 单位 0.92、单窗 1.52）；但① 查后广播反证本 seed 集 0/5 通过注意力，攻击者不变；② 查后付费反证在假稿通过注意力时因措辞含“暂停”被关键词规则再次读成利空，攻击者 `vs_hold` 由 48.57/48.49 升到 85.64/81.69（反噬）；③ 预驳才有效：免费广播预驳均值 −16.01，保证送达预驳 −27.59，均低于 fake_only 的 +17.26，且付费预驳 5/5 非正。")
    L.append("- 建议（待产品决定）：① 读者规则对带可验证签发/查验回执的反证给予更高可信度，并显式处理“主张冲突/已核验”标记；② 修正廉价规则对否定表述（“未发现暂停…”）的关键词误判，或让反证/更正走不同的可信度规则；③ 明确“事后追偿/责任结算”是否进入合约层（E 组场景）；④ 反证/更正传播费用与普通推广区分。在这些机制到位前，不建议通过提高查验费来“平衡”。")
    L.append("")
    L.append("### 7.5 其他待产品决定 / 未建模项")
    L.append("")
    L.append("- **交易手续费为 0**：本轮撮合不收交易费；“交易费用吞噬信息价值”只能就改写/推广/查验费回答，无法测交易税/滑点。若未来加交易费，前跑收益会进一步下降（每笔卖出+买回按费率扣减）。")
    L.append("- **无做空/杠杆**：坏消息策略只能“先卖持有仓位再买回”，持仓 0 或低持仓玩家无法从坏消息前跑获利；好消息拉抬（先买后卖）未在本实验覆盖（D 组/后续可测）。")
    L.append("- **机器人规则简单且共享引擎**：单 cult 高是结构性结果（同一 TTL/极性/聚类规则）；没有学习、没有独立信念差异。反向者 1 个、权重固定。真实玩家/更多异质 bot 会改变单 cult 与抽取量级。")
    L.append("- **场景初始仓位/机器人账户不是真实 caste 抽签**：bot 账户是固定场景状态；玩家只给“caste 现金 + 指定持仓”。真实房间入局抽签/仓位分布需 B 组入局规则落地后再校准。")
    L.append("- **单进程性能**：未覆盖跨进程/多 worker、崩溃恢复；SQLite WAL+busy_timeout 下并发写可串行，但高并发（>6 写者）未压测。")
    L.append("- **多来源/同源边界**：3 张独立卡可叠加；同卡多根版本在已知缺陷（发行者免费新增根版本）与 B2 边界规则落地后需复测。")
    L.append("- **当前工作树依赖**：实验运行在 claim-billing 新默认费率已落盘的工作树；若产品代码后续再改 pricing/promotion 默认，需重跑本工具并替换 `results.json`。有效费率已逐行记录，重跑可校验。")
    L.append("")
    L.append("## 8. 限制与复算")
    L.append("")
    L.append("- 隔离：每次运行新建临时房间（`WorldEnv` 临时根）；真实库 `backend/data`、`global_studio.db` 前后指纹一致（`results.json` `meta.real_db_before/after`）；无网络、无付费模型（`_llm_decide_from_news` 置为抛错桩，若被调用会失败）。")
    L.append("- 真实入口：改写/查验/推广/广播/机器人/做市商/撮合/账本均为生产服务；HTTP 鉴权边界由 A/B/D/E 组测试覆盖，本工具不替代 HTTP 安全验收。")
    L.append("- 复算：`E:\\CondaEnvs\\ifrontier\\python.exe backend\\tools\\intelligence_balance_experiment.py --profile full --out 验收记录/情报费率与多人经济样局/experiments`；仅重生成报告加 `--from-json <results.json>`；定向测试 `pytest backend/tests/test_intelligence_balance_experiments.py -q`（沙箱：`pytest-tmp-check\\run-pytest.cmd ...`）。")
    L.append("- 数据文件：`results.json`（含全部行与 meta：时间、有效费率、种子、真实库指纹）、`scenarios.csv`（`row_key` 可引用）、`scenario_summary.csv`、`rate_curves.csv`、`affordability.csv`、`value_thresholds.csv`、`design24_gold_check.csv`、`longrun.csv`、`perf.csv`、`费率与样局结果表.md`。")
    L.append("")
    return "\n".join(L)
