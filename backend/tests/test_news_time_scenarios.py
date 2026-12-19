"""Tests for the design-25/26 M3 fee/budget model and scenario harness (task-24).

Fee tests are pure arithmetic (fast).  Scenario tests use a tiny real-isolated
matrix: each row is a real ``WorldEnv`` room with real ledger/matching/MM/bot
runner/mutation/inspection; exploratory rows are explicitly marked
``execution_mode=exploratory_legacy`` / ``formal=False`` and must never be
reported as M1/M3 formal results.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
for _path in (str(ROOT / "backend" / "src"), str(ROOT / "backend" / "tests"), str(ROOT / "backend" / "tools")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import news_time_scenario_support as s  # noqa: E402


# ---------------------------------------------------------------------------
# Fee / budget arithmetic  [公式/预算]
# ---------------------------------------------------------------------------


def test_design25_six_slot_example_25pct_and_100pct() -> None:
    # Design 25 §5 example: 6 slots @4; 4 sent, 2 blocked.
    a25 = s.promotion_accounting(4.0, total_slots=6, sent=4, blocked=2, channel_fee_ratio=0.25)
    assert a25["reserved_cash"] == pytest.approx(24.0)
    assert a25["sent_cost_cash"] == pytest.approx(16.0)
    assert a25["channel_fee_cash"] == pytest.approx(2.0)
    assert a25["refund_cash"] == pytest.approx(6.0)
    assert a25["promoter_net_cost"] == pytest.approx(18.0)
    assert a25["suppression_spend_cash"] == pytest.approx(8.0)
    # 100% arm: blocked slots are not refunded -> net 24.
    a100 = s.promotion_accounting(4.0, total_slots=6, sent=4, blocked=2, channel_fee_ratio=1.0)
    assert a100["channel_fee_cash"] == pytest.approx(8.0)
    assert a100["refund_cash"] == pytest.approx(0.0)
    assert a100["promoter_net_cost"] == pytest.approx(24.0)
    # Unsent/failed slots refund in full (no channel fee).
    af = s.promotion_accounting(4.0, total_slots=6, sent=2, blocked=2, failed=2, channel_fee_ratio=0.25)
    assert af["refund_cash"] == pytest.approx(2 * 4.0 + 2 * 4.0 * 0.75)
    assert af["promoter_net_cost"] == pytest.approx(2 * 4.0 + 2 * 4.0 * 0.25)


def test_escrow_conservation_over_many_cases() -> None:
    for price in (2.0, 5.0, 10.0, 500.0):
        for total in (0, 3, 13, 100):
            for sent in range(0, total + 1):
                for blocked in range(0, total - sent + 1):
                    failed = total - sent - blocked
                    for ratio in (0.25, 1.0):
                        a = s.promotion_accounting(
                            price, total_slots=total, sent=sent, blocked=blocked, failed=failed, channel_fee_ratio=ratio
                        )
                        assert a["reserved_cash"] == pytest.approx(total * price)
                        assert a["promoter_net_cost"] == pytest.approx(a["sent_cost_cash"] + a["channel_fee_cash"])
                        assert a["promoter_net_cost"] + a["refund_cash"] == pytest.approx(a["reserved_cash"])
                        assert a["refund_cash"] >= -1e-9


def test_suppression_accounting_refunds_unused_budget() -> None:
    q = s.suppression_accounting(budget_cash=45.0, price_per_delivery=5.0, blocked=12)
    assert q["max_blocks"] == 9
    assert q["blocked_effective"] == 9
    assert q["spent_cash"] == pytest.approx(45.0)
    assert q["refunded_cash"] == pytest.approx(0.0)
    q2 = s.suppression_accounting(budget_cash=50.0, price_per_delivery=5.0, blocked=4)
    assert q2["spent_cash"] == pytest.approx(20.0)
    assert q2["refunded_cash"] == pytest.approx(30.0)


def test_batch_offsets_match_design25_windows_and_are_deterministic() -> None:
    for seed in s.SEEDS:
        offs = s.batch_offsets(seed)
        assert len(offs) == 3
        assert 6 <= offs[0] <= 10
        assert 12 <= offs[1] - offs[0] <= 20
        assert 12 <= offs[2] - offs[1] <= 20
        assert s.batch_offsets(seed) == offs
    assert s.batch_offsets(s.SEEDS[0], batches=1) == [s.batch_offsets(s.SEEDS[0])[0]]
    assert s.split_slots(13, 3) == [5, 4, 4]
    assert sum(s.split_slots(100, 3)) == 100
    assert s.split_slots(2, 3) == [1, 1, 0]


def test_campaign_plan_pre_and_late_suppression_costs_and_timing() -> None:
    seed = s.SEEDS[0]
    base = s.campaign_plan(5.0, 13, seed, channel_fee_ratio=0.25)
    assert base["reserved_cash"] == pytest.approx(65.0)
    assert base["sent"] == 13 and base["blocked"] == 0
    assert base["promoter_net_cost"] == pytest.approx(65.0)
    assert base["first_delivery_offset"] == base["unsuppressed_first_offset"]

    # Suppress 4 of the 13 first slots (first batch has 5): 4 blocked, 1 sent
    # in batch 1; batches 2/3 normal -> 9 delivered, first delivery still batch1.
    pre = s.campaign_plan(5.0, 13, seed, blocked_first=4, channel_fee_ratio=0.25)
    assert pre["blocked"] == 4 and pre["sent"] == 9
    assert pre["promoter_net_cost"] == pytest.approx(9 * 5.0 + 4 * 5.0 * 0.25)
    assert pre["suppression_spend_cash"] == pytest.approx(20.0)
    # Suppress a whole early batch -> first delivery moves to a later batch.
    pre_full = s.campaign_plan(5.0, 13, seed, blocked_first=5, channel_fee_ratio=0.25)
    assert pre_full["first_delivery_offset"] > base["first_delivery_offset"]
    assert pre_full["first_delivery_shift_seconds"] and pre_full["first_delivery_shift_seconds"] > 0

    # Late suppression: last 4 slots cancelled -> first delivery unchanged, coverage lost.
    late = s.campaign_plan(5.0, 13, seed, blocked_last=4, channel_fee_ratio=0.25)
    assert late["first_delivery_offset"] == base["first_delivery_offset"]
    assert late["last_delivery_offset"] < base["unsuppressed_last_offset"]
    assert late["sent"] == 9

    # All 13 blocked: no deliveries at all; 25% vs 100% channel fee.
    all25 = s.campaign_plan(5.0, 13, seed, blocked_first=13, channel_fee_ratio=0.25)
    assert all25["sent"] == 0 and all25["first_delivery_offset"] is None
    assert all25["promoter_net_cost"] == pytest.approx(13 * 5.0 * 0.25)
    assert all25["refund_cash"] == pytest.approx(13 * 5.0 * 0.75)
    assert all25["suppression_spend_cash"] == pytest.approx(65.0)
    all100 = s.campaign_plan(5.0, 13, seed, blocked_first=13, channel_fee_ratio=1.0)
    assert all100["promoter_net_cost"] == pytest.approx(65.0)
    assert all100["refund_cash"] == pytest.approx(0.0)


def test_depth_penalty_removed_and_legacy_baseline_kept() -> None:
    rows = {r["depth"]: r for r in s.depth_penalty_comparison()}
    assert rows[0]["old_500_per_delivery"] == pytest.approx(500.0)
    assert rows[1]["old_500_per_delivery"] == pytest.approx(1000.0)
    assert rows[4]["old_500_per_delivery"] == pytest.approx(2500.0)
    assert rows[13]["old_500_per_delivery"] == pytest.approx(7000.0)
    assert rows[4]["new_flat_5_total"] == pytest.approx(15.0)  # no depth surcharge
    assert rows[13]["new_flat_5_total"] == pytest.approx(15.0)
    assert rows[4]["saving_flat5_vs_old"] == pytest.approx(7_500.0 - 15.0)
    # 500 base and 1.0 mult remain the legacy defaults.
    assert s.legacy_per_delivery(1) == pytest.approx(1000.0)
    assert s.legacy_per_delivery(0) == pytest.approx(500.0)


def test_fee_sensitivity_covers_rates_ratios_and_zero_depth_penalty() -> None:
    rows = s.fee_sensitivity_rows()
    labels = {r["rate_label"] for r in rows}
    assert {"flat_2", "flat_5", "flat_10", "old_500_depth0", "old_500_depth1", "old_500_depth4", "old_500_depth13"} <= labels
    flat5_blocked_25 = next(r for r in rows if r["rate_label"] == "flat_5" and r["blocked_slots"] == 4 and r["channel_fee_ratio"] == 0.25)
    assert flat5_blocked_25["reserved_cash"] == pytest.approx(65.0)
    assert flat5_blocked_25["sent_cost_cash"] == pytest.approx(45.0)
    assert flat5_blocked_25["channel_fee_cash"] == pytest.approx(5.0)
    assert flat5_blocked_25["refund_cash"] == pytest.approx(15.0)
    assert flat5_blocked_25["promoter_net_cost"] == pytest.approx(50.0)
    flat5_blocked_100 = next(r for r in rows if r["rate_label"] == "flat_5" and r["blocked_slots"] == 4 and r["channel_fee_ratio"] == 1.0)
    assert flat5_blocked_100["channel_fee_cash"] == pytest.approx(20.0)
    assert flat5_blocked_100["refund_cash"] == pytest.approx(0.0)
    assert flat5_blocked_100["promoter_net_cost"] == pytest.approx(65.0)
    # Unblocked flat 5 campaign is 65; old depth1 for the same 13 is 13,000.
    flat5 = next(r for r in rows if r["rate_label"] == "flat_5" and r["blocked_slots"] == 0)
    old1 = next(r for r in rows if r["rate_label"] == "old_500_depth1" and r["blocked_slots"] == 0)
    assert flat5["promoter_net_cost"] == pytest.approx(65.0)
    assert old1["promoter_net_cost"] == pytest.approx(13_000.0)


def test_caste_budgets_same_price_no_class_discount() -> None:
    rows = s.caste_budget_rows(5.0)
    by = {(r["caste"], r["fraction"]): r for r in rows}
    assert by[("WORKING", "1pct")]["budget_cash"] == pytest.approx(500.0)
    assert by[("WORKING", "1pct")]["max_delivery_slots"] == 100
    assert by[("MIDDLE", "1pct")]["max_delivery_slots"] == 400
    assert by[("ELITE", "1pct")]["max_delivery_slots"] == 2000
    assert by[("ELITE", "100pct")]["max_delivery_slots"] == 200_000
    # Old depth1: WORKING 1% can afford 0 blocks; ELITE 1% 10 blocks.
    assert by[("WORKING", "1pct")]["legacy_depth1_blocks"] == 0
    assert by[("ELITE", "1pct")]["legacy_depth1_blocks"] == 10
    # Same rate for all castes: no discount field / identical slot price.
    assert {r["rate"] for r in rows} == {5.0}


def test_coalition_vs_rich_capacity_and_limits() -> None:
    rows = s.coalition_vs_rich_rows(5.0)
    by = {(r["fraction"], r["actor_group"]): r for r in rows}
    c1 = by[("1pct", "coalition_13_WORKING")]
    r1 = by[("1pct", "rich_1_ELITE")]
    assert c1["members"] == 13 and c1["pooled_budget"] == pytest.approx(6_500.0)
    assert r1["pooled_budget"] == pytest.approx(10_000.0)
    assert c1["ratio_vs_rich_pooled"] == pytest.approx(0.65)
    assert c1["max_delivery_slots"] == 1_300 and r1["max_delivery_slots"] == 2_000
    c100 = by[("100pct", "coalition_13_WORKING")]
    r100 = by[("100pct", "rich_1_ELITE")]
    assert c100["pooled_budget"] == pytest.approx(650_000.0)
    assert r100["pooled_budget"] == pytest.approx(1_000_000.0)
    # Same flat price for every actor group.
    assert {r["rate"] for r in rows} == {5.0}


def test_breakeven_and_value_thresholds() -> None:
    rows = s.breakeven_rows()
    by = {(r["value_source"], r["price_per_delivery"]): r for r in rows}
    three = by[("3_bots_300shares_high_liq", 5.0)]
    assert three["required_deliveries"] == 1
    # 13 bots: value 4.23 < flat 5 -> never viable; flat 2 needs 1 delivery.
    assert by[("13_bots_300shares_high_liq", 5.0)]["required_deliveries"] is None
    assert by[("13_bots_300shares_high_liq", 2.0)]["required_deliveries"] == 1
    assert by[("deep_liq_1000shares_3_bots", 10.0)]["required_deliveries"] == 1
    assert by[("deep_liq_1000shares_3_bots", 500.0)]["required_deliveries"] is None
    long_edit = s.breakeven_rows(mutation_cost=2047.40)
    req = {(r["value_source"], r["price_per_delivery"]): r["required_deliveries"] for r in long_edit}
    assert req[("3_bots_300shares_high_liq", 5.0)] > 100  # beyond a single 100-slot campaign
    thresholds = s.value_threshold_rows()
    assert any(r["rate"] == 5.0 and r["mutation_cost"] == 0.10 for r in thresholds)
    assert all(r["break_even_gross_extraction_3_recipients"] == pytest.approx(3 * r["rate"] + r["mutation_cost"]) for r in thresholds)


def test_scenario_configs_cover_a_to_f_and_rates() -> None:
    cfgs = s.build_scenario_configs("smoke")
    assert {c["scenario"] for c in cfgs} == {"A", "B", "C", "D", "E", "F"}
    keys = [s.scenario_row_key(c) for c in cfgs]
    assert len(keys) == len(set(keys)), "scenario row keys must be unique (including duplicate edit_paid arms)"
    a_rates = {c["rate"] for c in cfgs if c["scenario"] == "A" and c["arm"] == "edit_paid"}
    assert {2.0, 5.0, 10.0, 500.0} <= a_rates
    assert all(c["seed"] in s.SEEDS_SMOKE for c in cfgs)
    full = s.build_scenario_configs("full")
    assert all(c["seed"] in s.SEEDS for c in full)
    assert len(full) > len(cfgs)
    # Every scenario arm is in the documented ARMS vocabulary.
    assert all(c["arm"] in s.ARMS for c in cfgs)


# ---------------------------------------------------------------------------
# Scenario runner + report  (real isolated rooms; 1 seed, a few arms)
# ---------------------------------------------------------------------------


def test_exploratory_runner_real_room_and_formula_row(tmp_path: Path) -> None:
    cfgs = s.build_scenario_configs("smoke")
    work = tmp_path / "runs"
    cfg_a = next(
        c for c in cfgs
        if c["scenario"] == "A" and c["arm"] == "edit_paid" and abs(c["rate"] - 5.0) < 1e-9
        and c["caste"] == "MIDDLE" and c["seed"] == s.SEEDS_SMOKE[0]
    )
    row = s.run_scenario(cfg_a, work)
    assert not row["error"], row.get("error")
    assert row["execution_mode"] == "exploratory_legacy"
    assert row["formal"] is False
    assert row["timing_mode"] == "legacy"
    assert row["mutation_fee"] == pytest.approx(0.10)
    assert row["promotion_fee"] == pytest.approx(15.0)  # 3 bots * flat 5 emulation
    assert row["trader_vs_hold"] is not None
    assert row["last_price"] > 0
    # legacy immediate: first delivery and first bot order share the same sim second
    assert row["first_delivery_to_first_bot_order_seconds"] == 0.0
    assert "SELL=" in row["bot_actions"]

    formula_cfg = next(c for c in cfgs if c.get("formula_only"))
    frow = s.run_scenario(formula_cfg, work)
    assert frow["execution_mode"] == "fee_model"
    assert frow["formula_only"] is True
    assert frow["promo_reserved"] == pytest.approx(frow["promotion_slots"] * frow["rate"])
    assert frow["promo_reserved"] == pytest.approx(frow["promotion_fee"] + frow["channel_fee"] + frow["promo_refund"], abs=0.01)
    assert "未实际拦截" in frow["limitation"] or "公式/预算行" in frow["limitation"]


def test_formal_timed_suppression_uses_real_m3_escrow_and_channel_fee(tmp_path: Path) -> None:
    cfgs = s.build_formal_configs()
    cfg = next(
        c for c in cfgs
        if c["scenario"] == "F" and c["arm"] == "suppress_pre_25" and c["seed"] == s.FORMAL_SEEDS[0]
    )
    assert cfg["formal"] is True and cfg["promo_path"] == "new_economy"
    row = s._run_formal_scenario(cfg, "formal-f-pre25", tmp_path / "runs")
    assert not row["error"], row.get("error")
    assert row["execution_mode"] == "formal_timed"
    assert row["formal"] is True
    assert row["timing_mode"] == "timed"
    # 13 explicit bot recipients @ flat 5: reserve 65; SOURCE suppression budget
    # 65 blocks all 13 opportunities; 25% channel fee 16.25, refund 48.75.
    assert row["promotion_slots"] == 13
    assert row["promo_reserved"] == pytest.approx(65.0)
    assert row["promo_blocked"] == 13
    assert row["promotion_fee"] == pytest.approx(0.0)
    assert row["channel_fee"] == pytest.approx(16.25)
    assert row["promo_refund"] == pytest.approx(48.75)
    assert row["suppress_spent"] == pytest.approx(65.0)
    assert row["suppress_blocks"] == 13
    assert row["delivered_total"] == 0
    assert "SELL=0" in row["bot_actions"] and "BUY=0" in row["bot_actions"]
    assert row["rich_abs_pnl"] is not None


def test_tool_fee_section_and_from_json_regeneration(tmp_path: Path) -> None:
    import news_time_experiments as lab

    out = tmp_path / "exp"
    code = lab.main(["--sections", "fees", "--out", str(out)])
    assert code == 0
    for name in ("results.json", "REPORT.md", "费率与预算表.md", "fee_sensitivity.csv", "caste_budget.csv", "coalition_vs_rich.csv", "breakeven.csv"):
        assert (out / name).exists(), name
    report = (out / "REPORT.md").read_text(encoding="utf-8")
    assert "待产品决定" in report
    assert "flat" in report or "费率" in report
    table = (out / "费率与预算表.md").read_text(encoding="utf-8")
    assert "flat 5" in table or "flat_5" in table
    # from-json regenerates the same reports deterministically
    before_report = report
    before_table = table
    assert lab.main(["--from-json", str(out / "results.json"), "--out", str(out)]) == 0
    assert (out / "REPORT.md").read_text(encoding="utf-8") == before_report
    assert (out / "费率与预算表.md").read_text(encoding="utf-8") == before_table
