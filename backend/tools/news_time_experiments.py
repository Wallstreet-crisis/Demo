"""Design-25/26 M3 multiplayer economic experiments (task-24 / balance-lab).

Purpose
-------
1. Reproducible fee / budget / timing tables for the new M3 economy:
   flat promotion 2 / 5 / 10 per delivery (default 5, no depth surcharge),
   old 500 x (1 + depth) baseline, 3 batches (6-10s first, 12-20s cadence),
   suppression budget buying future opportunities, 25% / 100% blocked
   channel fee, real escrow accounting, caste budgets (50k / 200k / 1M),
   low-caste coalition (13 WORKING) vs rich (1 ELITE), break-even coverage
   and no-depth-penalty comparison.  These are ``[公式/预算]`` rows.
2. Scenarios A-F on real isolated rooms (real SQLite ledger, matching, MM,
   production bot cohorts, scenario cards/guidance, mutation/inspection and
   -- when available -- M1 queue / M2-A natural propagation / M3 promotion &
   suppression).  Every scenario row is labelled with its execution mode and
   pipeline; exploratory legacy rows say ``formal=False`` and are never mixed
   into formal M1/M3 conclusions.
3. CSV / JSON / Markdown artifacts under the acceptance experiments folder.

Commands
--------
    E:\\CondaEnvs\\ifrontier\\python.exe backend\\tools\\news_time_experiments.py ^
        --profile smoke --out 验收记录/信息传播与历史记忆/experiments
    E:\\CondaEnvs\\ifrontier\\python.exe backend\\tools\\news_time_experiments.py ^
        --profile full --out 验收记录/信息传播与历史记忆/experiments
    # reports only from an existing results.json:
    E:\\CondaEnvs\\ifrontier\\python.exe backend\\tools\\news_time_experiments.py ^
        --from-json 验收记录/信息传播与历史记忆/experiments/results.json
    pytest backend/tests/test_news_time_scenarios.py -q

Sections: ``fees`` (formula tables), ``scenarios`` (A-F real-room matrix),
``report`` (always written at the end).
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
TESTS = BACKEND / "tests"
for _path in (str(BACKEND / "src"), str(TESTS)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import news_time_scenario_support as s  # noqa: E402

DEFAULT_OUT = ROOT / "验收记录" / "信息传播与历史记忆" / "experiments"


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _git_state() -> Dict[str, Any]:
    state = {"git_head": "unknown", "git_dirty": None, "branch": None}
    try:
        state["git_head"] = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=str(ROOT), text=True).strip()
        state["git_dirty"] = bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=str(ROOT), text=True).strip())
        state["branch"] = subprocess.check_output(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=str(ROOT), text=True).strip()
    except Exception:
        pass
    return state


def _real_db_fingerprint() -> Dict[str, Any]:
    """Fingerprint real (non-isolated) databases; experiments must not touch them."""

    import hashlib

    targets = [
        BACKEND / "data" / "ledger.db",
        BACKEND / "data" / "ledger.db-wal",
        BACKEND / "data" / "ledger.db-shm",
        BACKEND / "data" / "rooms",
        BACKEND / "global_studio.db",
        BACKEND / "ifrontier.db",
        ROOT / "global_studio.db",
    ]
    out: Dict[str, Any] = {}
    for path in targets:
        key = str(path.relative_to(ROOT)).replace("\\", "/")
        if path.is_dir():
            digest = hashlib.sha256()
            count = 0
            for child in sorted(path.rglob("*")):
                if child.is_file():
                    count += 1
                    digest.update(child.name.encode("utf-8", "ignore"))
                    try:
                        digest.update(child.read_bytes())
                    except Exception:
                        pass
            out[key] = {"kind": "dir", "files": count, "sha256": digest.hexdigest()}
        elif path.exists():
            digest = hashlib.sha256()
            digest.update(path.read_bytes())
            out[key] = {"kind": "file", "size": path.stat().st_size, "sha256": digest.hexdigest()}
        else:
            out[key] = {"kind": "absent"}
    return out


def _write_csv(path: Path, rows: Sequence[Dict[str, Any]], columns: Optional[Sequence[str]] = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        path.write_text("", encoding="utf-8-sig")
        return
    fields = list(columns) if columns else list(rows[0].keys())
    seen = set(fields)
    for row in rows:
        for key in row:
            if key not in seen:
                seen.add(key)
                fields.append(key)
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key, "") for key in fields})


# ---------------------------------------------------------------------------
# Fee / budget section  [公式/预算]
# ---------------------------------------------------------------------------


def build_fee_tables() -> Dict[str, Any]:
    tables = {
        "fee_sensitivity": s.fee_sensitivity_rows(),
        "depth_penalty": s.depth_penalty_comparison(),
        "caste_budget": s.caste_budget_rows(s.DEFAULT_PROMOTION_RATE),
        "caste_budget_rate2": s.caste_budget_rows(2.0),
        "caste_budget_rate10": s.caste_budget_rows(10.0),
        "coalition_vs_rich": s.coalition_vs_rich_rows(s.DEFAULT_PROMOTION_RATE),
        "coalition_vs_rich_rate10": s.coalition_vs_rich_rows(10.0),
        "breakeven": s.breakeven_rows(),
        "breakeven_old_rates": s.breakeven_rows(mutation_cost=0.10)
        + s.breakeven_rows(mutation_cost=2047.40),
        "value_thresholds": s.value_threshold_rows(),
        "batch_schedules": [
            {
                "seed": seed,
                "offsets_seconds": s.batch_offsets(seed),
                "slots_13": s.split_slots(13, 3),
                "first_offset": s.batch_offsets(seed)[0],
                "last_offset": s.batch_offsets(seed)[-1],
            }
            for seed in s.SEEDS
        ],
    }
    return tables


def fee_markdown(data: Dict[str, Any]) -> str:
    tables = data.get("fees") or {}
    meta = data.get("meta") or {}
    lines: List[str] = []
    lines.append("# 设计 25 M3 费率/预算/时序表（`[公式/预算]`）")
    lines.append("")
    lines.append(
        f"> 生成于 {meta.get('finished_at_utc', '?')}；基线 `{meta.get('git_head', '?')}`；profile=`{meta.get('profile', '?')}`。"
        "全部为纯公式/预算，不含房间成交；房间结果见 `scenarios.csv` 与 `REPORT.md`/`06-多人经济样局.md`。"
    )
    lines.append("")
    lines.append("## 1. 费率与时序口径")
    lines.append("")
    lines.append("- 新路径：推广 **flat 2 / 5 / 10** 每有效送达（默认 **5**），**取消编辑深度加价**；首批 6–10s、后续批间隔 12–20s、共 **3 批**；受众上限 100。")
    lines.append("- 旧基线：`/news/propagate` 仍为 **500 × (1 + depth×1.0)** 每送达（depth1=1,000；depth4=2,500；depth13=7,000），仅作旧路径对照。")
    lines.append("- 压制：买家预留预算；每拦截一个未来等价曝光付 **P**；未用余额释放；可拦尚未发出的推广批次/自然机会，不删已送达、不回滚成交、不阻止事实/合约/登记/查验。")
    lines.append("- 被拦主动推广渠道费：**25%**（100% 为对照臂）：推广方被拦部分付 `ratio×P`、退 `(1-ratio)×P`；100% 时被拦不退款。压制方始终付 `P`。")
    lines.append("")
    lines.append("## 2. 推广/压制 fee 对照（13 个推广位，3 批）")
    lines.append("")
    rows = tables.get("fee_sensitivity") or []
    lines.append("| 路径 | 倍率 | 每送达 | 被拦位 | 渠道费率 | 预留 | 已发 | 渠道费 | 退款 | 推广方净支出 | 压制方支出 | 首批→末批(s) | 备注 |")
    lines.append("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |")
    for r in rows:
        lines.append(
            f"| {r['pricing_path']} | {r['rate_label']} | {r['price_per_delivery']:g} | {r['blocked_slots']} | {r['channel_fee_ratio']:g} | "
            f"{r['reserved_cash']:g} | {r['sent_cost_cash']:g} | {r['channel_fee_cash']:g} | {r['refund_cash']:g} | "
            f"{r['promoter_net_cost']:g} | {r['suppression_spend_cash']:g} | {r['first_delivery_offset']}→{r['last_delivery_offset']} | {r['note']} |"
        )
    lines.append("")
    lines.append("- 设计 25 示例（6 位 @4）：预留 24；4 已发=16；2 被拦；25% 臂渠道费 2、退款 6、压制方付 8 → 推广方净支出 **18**；100% 臂渠道费 8、退款 0 → 净支出 **24**（`promotion_accounting` 单元测试逐项核对）。")
    lines.append("- 生态含义：25% 下推广方被拦只需承担 1/4 价（可拿退款重试），压制方付全价 → 压制更贵、偏向保护推广；100% 下双方均付全价 → 对称但推广方试错成本更高、对刷稿威慑更强。需在 B/F 场景看压制预算是否值得。")
    lines.append("")
    lines.append("## 3. 取消深度惩罚（3 个送达）")
    lines.append("")
    lines.append("| 编辑深度 | 旧 500 每送达 | 旧 3 人总价 | 新 flat 2 | 新 flat 5 | 新 flat 10 | flat5 相对旧节省 | 旧/flat5 倍数 |")
    lines.append("| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for r in tables.get("depth_penalty") or []:
        lines.append(
            f"| {r['depth']} | {r['old_500_per_delivery']:g} | {r['old_500_total']:g} | {r['new_flat_2_total']:g} | {r['new_flat_5_total']:g} | "
            f"{r['new_flat_10_total']:g} | {r['saving_flat5_vs_old']:g} | {r['ratio_old_to_flat5']:g}× |"
        )
    lines.append("")
    lines.append("- 旧 500/深度惩罚使 4 人接力链（depth4）的 3 人推广从 3,000 涨到 7,500、13 人链 21,000；取消深度惩罚后不论 1 人/4 人/13 人编辑，3 个送达都是同一口价（flat 5 = 15）。合作只承担改写/交接成本，不再被推广二次惩罚。")
    lines.append("")
    lines.append("## 4. 阶级预算（1% / 10% / 100% 现金；flat 5）")
    lines.append("")
    lines.append("| 阶级 | 现金 | 预算档 | 预算 | 可买送达位 | 3 人活动数 | 13 人活动数 | 100 人全场数 | 可买压制拦截 | 旧 depth1 拦截数 |")
    lines.append("| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for r in tables.get("caste_budget") or []:
        lines.append(
            f"| {r['caste']} | {r['cash']:g} | {r['fraction']} | {r['budget_cash']:g} | {r['max_delivery_slots']} | {r['max_campaigns_3_recipients']} | "
            f"{r['max_campaigns_13_recipients']} | {r['max_full_audience_100_slots']} | {r['suppression_blocks_affordable']} | {r['legacy_depth1_blocks']} |"
        )
    lines.append("")
    lines.append("同价验证：`rate` 与 `caste` 无关；预算 = 现金×比例，服务 = 预算÷P。1% 现金下 WORKING 可买 100 个 flat-5 送达位（旧 depth1 只能买 0.5 个）；100% 现金下 ELITE 可买 200,000 位（远超单房间受众上限 100×3 批=300 位）。**阶级差在绝对预算容量，不在单价。**")
    lines.append("")
    lines.append("## 5. 低阶级联盟（13 WORKING）vs 富豪（1 ELITE）")
    lines.append("")
    lines.append("| 现金档 | 组 | 人数 | 人均预算 | 资金池 | flat5 送达位 | 13人×3批活动数 | 可买拦截 | 相对富豪池 |")
    lines.append("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for r in tables.get("coalition_vs_rich") or []:
        lines.append(
            f"| {r['fraction']} | {r['actor_group']} | {r['members']} | {r['per_member_budget']:g} | {r['pooled_budget']:g} | {r['max_delivery_slots']} | "
            f"{r['campaigns_13x3batches']:g} | {r['max_blocks']} | {r['ratio_vs_rich_pooled']:g} |"
        )
    lines.append("")
    lines.append("- 13 个 WORKING 全员 100% 现金池 = 650,000，为 1 个 ELITE 的 0.65 倍；10% 档 65,000 vs 100,000（0.65×）；1% 档 6,500 vs 10,000（0.65×）。13 人无法在“同等比例预算”下超过富豪，必须**全员押上更高比例**（例如 13 人 10% vs 富豪 1%：65,000 vs 10,000，6.5×）才可能在拦截/曝光量上压过。\n- 单房间受众上限 100 × 3 批 = 300 位：1% 预算下双方都能覆盖全场；富豪的相对优势更来自**压制与多轮消耗**，不是单价或单次覆盖。\n- 若富豪只出 1%（10,000 → 2,000 个 flat-5 拦截位），13 人各出 1% 池 6,500（1,300 位）仍不足以在 300 位上限内耗尽；但 13 人各出 10%（65,000 → 13,000 位）即可让富豪 1% 预算的拦截在数百次曝光后耗尽。**“低阶级联合”要有效，必须提高出资比例或限制富豪单轮预算；同等资金下没有阶级折扣。**")
    lines.append("")
    lines.append("## 6. 盈亏平衡（上轮抽取量级假设；本轮 timed 实测后替换）")
    lines.append("")
    lines.append("`required = ceil((mutation + handoff) / (每送达毛利 − P))`；每送达毛利取上轮真实成交/账本的 3/7/13 bot 与深度大盘口量级（`ROUND24_VALUE_PER_RECIPIENT`），仅作规划启发式。")
    lines.append("")
    lines.append("| 价值来源 | 每送达毛利 | P=2 所需送达 | P=5 所需送达 | P=10 所需送达 | P=500 所需送达 |")
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: |")
    by_value: Dict[str, Dict[float, Any]] = {}
    for r in tables.get("breakeven") or []:
        by_value.setdefault(r["value_source"], {})[r["price_per_delivery"]] = r["required_deliveries"]
    for source, mapping in by_value.items():
        val = next(x["value_per_recipient"] for x in tables["breakeven"] if x["value_source"] == source)
        lines.append(
            f"| {source} | {val:g} | {mapping.get(2.0)} | {mapping.get(5.0)} | {mapping.get(10.0)} | {mapping.get(500.0)} |"
        )
    lines.append("")
    lines.append("- 读法：3 bot 场景（每送达 ~16.85）flat 5 只花 15 → 单轮毛利 +35.5；7 bot（~7.49）flat 5 花 35 → +17.4；13 bot（~4.23）flat 5 花 65 > 毛利 55 → **−10**，flat 2 花 26 → +29；deep/1000 股（~56.13）flat 10 花 30 → 仍 +138。**默认 5 适合小受众定向；大受众要么降到 2，要么提高每读者价值（大盘口/大仓位），否则边际读者不覆盖单价。**")
    lines.append("- 80 单位长稿改写费 2,047.40 在任何 P≥2 下都需 ~173+ 个有效送达，远超单房间一次活动受众（≤100），故“长稿+付费推广”不成立；长稿只在免费/自然渠道且不追求交易回收时才有意义。")
    lines.append("")
    lines.append("## 7. 3 批到达时刻（种子固定）")
    lines.append("")
    lines.append("| seed | 批到达偏移(s) | 13 位分批 | 首批 | 末批 |")
    lines.append("| ---: | --- | --- | ---: | ---: |")
    for r in tables.get("batch_schedules") or []:
        lines.append(f"| {r['seed']} | {r['offsets_seconds']} | {r['slots_13']} | {r['first_offset']} | {r['last_offset']} |")
    lines.append("")
    lines.append("- 压制若拦住第 1 批，剩余读者最早在第 2 批到达（延迟约 12–20s）；拦住第 2/3 批则减少覆盖但首达提前。实际延迟由房间时钟与 M3 队列执行，`[公式]` 表只给上界/下界。")
    lines.append("")
    lines.append("## 8. 建议（费率，待产品决定）")
    lines.append("")
    lines.append("1. **保留 flat 5 默认 + 无深度惩罚**：与“3–7 个定向读者”的单轮毛利同量级；2 作为“大众/广覆盖”实验档，10 作为“高价值/大盘口”档；旧 500 保留为旧路径对照，不应作为新路径默认。")
    lines.append("2. **被拦渠道费 25% 起步、100% 作为对照**：25% 让被拦推广方可拿退款重试，压制方承担全价，偏向保护推广与信息流通；若实测刷稿/骚扰严重，再评估 100%。")
    lines.append("3. **保留 3 批/6–10s+12–20s**：给被压制方 12–20s 的反制/查验/抢跑窗口，同时让首达足够快；不建议零延迟穿透。")
    lines.append("4. **阶级与联盟**：同价、无折扣应坚持；不要给低阶级折扣或富豪折价（会破坏“同等金钱同等服务”）。低阶级联合的有效性取决于出资比例与单轮预算上限，而不是单价；若希望联盟可对抗富豪，需要限制单轮压制预算或按“人”而不是“钱”设上限（待产品决定）。")
    lines.append("5. **受众上限**：单房间 100 位 × 3 批使 1% 预算即可覆盖全场；若要让预算成为真实约束，需按房间规模动态设上限/定价（设计 25 已指出全球套餐按房间经济规模报价，不随后台 bot 数涨价）。")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def write_artifacts(out_dir: Path, data: Dict[str, Any]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    fees = data.get("fees") or {}
    for name, rows in fees.items():
        if rows:
            _write_csv(out_dir / f"{name}.csv", rows)
    scenarios = data.get("scenarios") or []
    if scenarios:
        _write_csv(out_dir / "scenario_rows.csv", scenarios)
    summaries = data.get("scenario_summary") or []
    if summaries:
        _write_csv(out_dir / "scenario_summary.csv", summaries)
    (out_dir / "results.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=1, default=str), encoding="utf-8"
    )
    (out_dir / "费率与预算表.md").write_text(fee_markdown(data), encoding="utf-8")
    try:
        from news_time_scenario_support import build_report_markdown

        (out_dir / "REPORT.md").write_text(build_report_markdown(data), encoding="utf-8")
    except Exception as exc:  # pragma: no cover - report module is optional during bootstrap
        (out_dir / "REPORT.md").write_text(
            f"# REPORT (report generator unavailable: {exc})\n\nSee `scenarios.csv`, `scenario_summary.csv`, `费率与预算表.md`.\n",
            encoding="utf-8",
        )


def run_experiments(
    *,
    profile: str,
    sections: Sequence[str],
    out_dir: Path,
    workdir: Optional[Path] = None,
    keep_workdir: bool = False,
) -> Dict[str, Any]:
    started = time.time()
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    auto_workdir = workdir is None
    workdir = Path(workdir) if workdir else Path(tempfile.mkdtemp(prefix="if-newstime-exp-"))
    room_sections = bool({"scenarios", "formal"} & set(sections))
    # Fee-only / report-only runs never open a room; skip the real-DB read so
    # unit tests (and fee recomputation) do not touch backend/data.
    real_before = _real_db_fingerprint() if room_sections else {}
    data: Dict[str, Any] = {
        "meta": {
            "task": "task-24 (M3 multiplayer scenarios / fee analysis, design 25/26)",
            "owner": "balance-lab",
            "started_at_utc": _now_iso(),
            "profile": profile,
            "seeds": list(s.SEEDS if profile == "full" else s.SEEDS_SMOKE),
            "rates": list(s.CANDIDATE_RATE_VALUES),
            "legacy_promotion_base": s.LEGACY_PROMOTION_BASE,
            "legacy_promotion_mult": s.LEGACY_PROMOTION_MULT,
            "blocked_channel_fee_ratios": list(s.BLOCKED_CHANNEL_FEE_RATIOS),
            "promotion_batches": s.DEFAULT_BATCHES,
            "promotion_first_delay_range": list(s.PROMOTE_FIRST_DELAY),
            "promotion_batch_interval_range": list(s.PROMOTE_BATCH_INTERVAL),
            "castes": dict(s.CASTES),
        "real_db_before": real_before,
        "real_db_checked": room_sections,
            "workdir": str(workdir) if (keep_workdir or not auto_workdir) else "auto-temp (removed)",
        }
    }
    data["meta"].update(_git_state())

    if "fees" in sections:
        data["fees"] = build_fee_tables()

    if "scenarios" in sections:
        from news_time_scenario_support import run_scenario_matrix

        rows, errors, summary = run_scenario_matrix(
            profile=profile, out_dir=out_dir, workdir=workdir, keep_workdir=keep_workdir
        )
        data["scenarios"] = rows
        data["scenario_summary"] = summary
        data["meta"]["scenario_runs"] = len(rows)
        data["meta"]["scenario_errors"] = errors

    if "formal" in sections:
        from news_time_scenario_support import FORMAL_SEEDS, run_formal_matrix

        rows, errors, summary = run_formal_matrix(workdir=workdir, keep_workdir=keep_workdir)
        data["scenarios"] = rows
        data["scenario_summary"] = summary
        data["meta"]["scenario_runs"] = len(rows)
        data["meta"]["scenario_errors"] = errors
        data["meta"]["mode"] = "formal_timed"
        data["meta"]["profile"] = "formal"
        data["meta"]["seeds"] = list(FORMAL_SEEDS)
        data["meta"]["rates"] = [2.0, 5.0, 10.0, 500.0]

    real_after = _real_db_fingerprint() if room_sections else {}
    data["meta"]["real_db_after"] = real_after
    data["meta"]["real_db_unchanged"] = real_before == real_after
    data["meta"]["finished_at_utc"] = _now_iso()
    data["meta"]["total_seconds"] = round(time.time() - started, 2)
    write_artifacts(out_dir, data)
    if auto_workdir and not keep_workdir:
        shutil.rmtree(workdir, ignore_errors=True)
    return data


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Design-25/26 M3 multiplayer scenarios and fee analysis")
    parser.add_argument("--profile", choices=("smoke", "full", "formal"), default="smoke")
    parser.add_argument("--sections", default="fees,scenarios")
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--from-json", default=None, help="regenerate reports/tables from an existing results.json")
    parser.add_argument("--workdir", default=None)
    parser.add_argument("--keep-workdir", action="store_true")
    args = parser.parse_args(argv)

    out_dir = Path(args.out)
    if args.from_json:
        source = Path(args.from_json)
        data = json.loads(source.read_text(encoding="utf-8"))
        if source.resolve().parent != out_dir.resolve():
            out_dir.mkdir(parents=True, exist_ok=True)
        write_artifacts(out_dir, data)
        print(f"[report] wrote {out_dir}")
        return 0

    sections = [part.strip() for part in args.sections.split(",") if part.strip()]
    if args.profile == "formal" and "formal" not in sections:
        sections = [part for part in sections if part != "scenarios"] + ["formal"]
    if args.profile != "formal" and "formal" in sections:
        sections = [part for part in sections if part != "formal"]
    workdir = Path(args.workdir) if args.workdir else None
    if args.keep_workdir and workdir is None:
        workdir = out_dir / f"workdir-{uuid.uuid4().hex[:8]}"
    if workdir is not None and not workdir.is_absolute():
        workdir = (ROOT / workdir).resolve()
    data = run_experiments(
        profile=args.profile, sections=sections, out_dir=out_dir, workdir=workdir,
        keep_workdir=bool(args.keep_workdir),
    )
    meta = data["meta"]
    print(
        f"[done] profile={args.profile} attempts={meta.get('scenario_runs', 0)} errors={meta.get('scenario_errors', 0)} "
        f"seconds={meta.get('total_seconds')} real_db_unchanged={meta.get('real_db_unchanged')} out={out_dir}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
