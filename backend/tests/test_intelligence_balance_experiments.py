"""Tests for the Design 24 intelligence balance lab (task-17 / F组).

Covered here:
* real `_pricing_for` curves vs the design-24 gold table, ratio controls
  (mutation 1.08/1.10/1.12, inspection 1.06/1.08/1.10), chargeability bounds
  and real-caste affordability;
* story construction: one-character edit flips visible polarity, 16/71/80/120
  unit edits have exact distance, structured-claim billing (auto/custom/body-only);
* a real isolated `tiny` matrix run through the tool: effective rates recorded
  on every row, real ledger/trade reconciliation invariants, counterfactual /
  counter / cooperation / multi-source groups, real-save fingerprint unchanged,
  report + consolidated table generated, `--from-json` report regeneration;
* the performance smoke: broadcast fan-out, long chain + deep inspection,
  concurrent edits/inspections, multi-room isolation, restart persistence,
  ledger consistency and many-bot reactions.

All runs are isolated temp rooms under pytest `tmp_path`; no paid model, no
network, no real save writes (the tool itself also records before/after
fingerprints of `backend/data` and `global_studio.db`).

Run:  pytest backend/tests/test_intelligence_balance_experiments.py -q
"""
from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TESTS = Path(__file__).resolve().parent
TOOLS = ROOT / "backend" / "tools"
for _p in (str(TESTS), str(TOOLS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import intelligence_balance_experiment as lab  # noqa: E402
from intelligence_balance_support import (  # noqa: E402
    CLAIM_UP_AUTO, FAKE_1_TEXT, ROOT_TEXT, RATE_SPECS, _cfg, _claim_pair, _edit_text,
    build_scenario_configs, product_default_rates, run_scenario,
)

NEW_DEFAULT = {"mutation_p": 0.10, "mutation_r": 1.10, "inspection_p": 0.05, "inspection_r": 1.08}


def _curve(rates, spec: str, op: str, units: int):
    for row in rates["curves"]:
        if row["rate_spec"] == spec and row["op"] == op and row["units"] == units:
            return row
    raise AssertionError(f"missing curve {spec}/{op}/{units}")


def _afford(rates, spec: str, caste: str, op: str, frac: float):
    for row in rates["affordability"]:
        if row["rate_spec"] == spec and row["caste"] == caste and row["op"] == op and abs(float(row["budget_fraction"]) - frac) < 1e-9:
            return row
    raise AssertionError(f"missing affordability {spec}/{caste}/{op}/{frac}")


# ---------------------------------------------------------------------------
# 1. Pricing formulas, ratio controls, gold table, chargeability, affordability
# ---------------------------------------------------------------------------


def test_design24_gold_table_matches_real_pricing():
    rates = lab.build_rate_tables()
    gold = rates["gold"]
    assert len(gold) == 13 + 13
    assert [g for g in gold if not g["match"]] == []
    m = {g["units"]: g["actual"] for g in gold if g["op"] == "MUTATE"}
    i = {g["units"]: g["actual"] for g in gold if g["op"] == "INSPECT"}
    assert m == {1: 0.1, 5: 0.61, 10: 1.59, 16: 3.59, 20: 5.73, 30: 16.45, 40: 44.26, 57: 227.76, 60: 303.48, 69: 716.95, 80: 2047.4, 100: 13779.61, 120: 92708.07}
    assert i == {1: 0.05, 5: 0.29, 10: 0.72, 16: 1.52, 20: 2.29, 30: 5.66, 40: 12.95, 57: 49.61, 60: 62.66, 69: 125.88, 80: 294.35, 100: 1374.23, 120: 6407.5}
    # every gold row is charged by the real default policy (new defaults landed)
    assert _curve(rates, "new_default", "MUTATE", 1)["rate_source"] in {"product_default", "env_injection"}
    assert _curve(rates, "new_default", "MUTATE", 80)["pricing_version"].startswith("cumulative-cents")


def test_ratio_controls_are_effective_and_distinct():
    rates = lab.build_rate_tables()
    # mutation ratios 1.08 / 1.10 / 1.12
    mut = {spec: _curve(rates, spec, "MUTATE", 80) for spec in ("mutation_r_1.08", "new_default", "mutation_r_1.12")}
    assert [mut[s]["r"] for s in ("mutation_r_1.08", "new_default", "mutation_r_1.12")] == [1.08, 1.10, 1.12]
    assert [mut[s]["p"] for s in mut] == [0.1, 0.1, 0.1]
    assert mut["mutation_r_1.08"]["cumulative_fee"] == 588.69
    assert mut["new_default"]["cumulative_fee"] == 2047.40
    assert mut["mutation_r_1.12"]["cumulative_fee"] == 7214.57
    # inspection ratios 1.06 / 1.08 / 1.10
    ins = {spec: _curve(rates, spec, "INSPECT", 80) for spec in ("inspection_r_1.06", "new_default", "inspection_r_1.10")}
    assert [ins[s]["r"] for s in ("inspection_r_1.06", "new_default", "inspection_r_1.10")] == [1.06, 1.08, 1.10]
    assert [ins[s]["p"] for s in ins] == [0.05, 0.05, 0.05]
    assert ins["inspection_r_1.06"]["cumulative_fee"] == 87.33
    assert ins["new_default"]["cumulative_fee"] == 294.35
    assert ins["inspection_r_1.10"]["cumulative_fee"] == 1023.70
    # ratio controls only touch their own op (inspection stays 1.08 in mutation controls)
    assert _curve(rates, "mutation_r_1.08", "INSPECT", 80)["r"] == 1.08
    assert _curve(rates, "inspection_r_1.06", "MUTATE", 80)["r"] == 1.10
    # old rates / linear controls are still reproduced (old wipes out at 57 units)
    old = _curve(rates, "old_rates", "MUTATE", 57)
    assert old["r"] == 2.0 and old["chargeable"] is False and old["storable"] is False
    linear = _curve(rates, "linear_old", "MUTATE", 80)
    assert linear["r"] == 1.0 and linear["cumulative_fee"] == 4.0


def test_chargeability_and_consumed_bounds():
    rates = lab.build_rate_tables()
    # New defaults: mutation chargeable through 337 units, 338+ refused; inspection 423 / 424.
    assert _curve(rates, "new_default", "MUTATE", 337)["chargeable"] is True
    assert _curve(rates, "new_default", "MUTATE", 338)["chargeable"] is False
    assert _curve(rates, "new_default", "INSPECT", 423)["chargeable"] is True
    assert _curve(rates, "new_default", "INSPECT", 424)["chargeable"] is False
    # 4096 / 8192 are refused, never silently truncated
    for op in ("MUTATE", "INSPECT"):
        for n in (4096, 8192):
            row = _curve(rates, "new_default", op, n)
            assert row["chargeable"] is False and row["storable"] is False
            assert isinstance(row["cumulative_fee"], str)  # unrepresentable huge value kept as text


def test_affordability_uses_real_castes_and_design24_numbers():
    rates = lab.build_rate_tables()
    from ifrontier.domain.players.caste import get_caste_config

    assert get_caste_config("WORKING").initial_cash == 50_000.0
    assert get_caste_config("MIDDLE").initial_cash == 200_000.0
    assert get_caste_config("ELITE").initial_cash == 1_000_000.0
    # design 24: 1% budget -> 65 / 79 / 96 mutation units; inspection 86 / 104 / 125
    assert [_afford(rates, "new_default", c, "MUTATE", 0.01)["max_units"] for c in ("WORKING", "MIDDLE", "ELITE")] == [65, 79, 96]
    assert [_afford(rates, "new_default", c, "INSPECT", 0.01)["max_units"] for c in ("WORKING", "MIDDLE", "ELITE")] == [86, 104, 125]
    assert [_afford(rates, "new_default", c, "MUTATE", 0.01)["fee_at_max"] for c in ("WORKING", "MIDDLE", "ELITE")] == [489.37, 1861.18, 9411.34]
    # full-cash caps: mutation 113 / 128 / 144; inspection 146 / 164 / 185
    assert [_afford(rates, "new_default", c, "MUTATE", 1.0)["max_units"] for c in ("WORKING", "MIDDLE", "ELITE")] == [113, 128, 144]
    assert [_afford(rates, "new_default", c, "INSPECT", 1.0)["max_units"] for c in ("WORKING", "MIDDLE", "ELITE")] == [146, 164, 185]
    # 80 units is affordable for all; 120 units exceeds WORKING cash but not MIDDLE/ELITE
    assert _curve(rates, "new_default", "MUTATE", 80)["cumulative_fee"] <= 50_000.0
    assert _curve(rates, "new_default", "MUTATE", 120)["cumulative_fee"] == 92_708.07 > 50_000.0
    assert _curve(rates, "new_default", "MUTATE", 120)["cumulative_fee"] < 200_000.0
    # ratio variants shift long-edit affordability, not the 1% short-edit range much
    # 1% of WORKING cash (500) buys 77 / 65 / 56 units at mutation ratio 1.08 / 1.10 / 1.12
    assert {spec: _afford(rates, spec, "WORKING", "MUTATE", 0.01)["max_units"] for spec in ("mutation_r_1.08", "new_default", "mutation_r_1.12")} == {"mutation_r_1.08": 77, "new_default": 65, "mutation_r_1.12": 56}


def test_story_texts_polarity_units_and_claim_billing():
    from ifrontier.services.news_intelligence import visible_text_polarity
    from ifrontier.services.news_mutation_claims import claim_billing, normalize_visible_claim
    from ifrontier.services.news_patch import edit_distance, visible_units

    assert len(EXT := lab.EXT) >= 120
    assert visible_text_polarity(ROOT_TEXT) == 1.0
    assert visible_text_polarity(FAKE_1_TEXT) == -1.0
    assert visible_text_polarity(EXT) == -1.0
    assert edit_distance(ROOT_TEXT, FAKE_1_TEXT) == 1
    assert edit_distance(ROOT_TEXT, _edit_text(1)) == 1
    for n in (16, 71, 80, 120):
        assert edit_distance(ROOT_TEXT, _edit_text(n)) == n
        assert visible_text_polarity(_edit_text(n)) == -1.0
        assert len(visible_units(_edit_text(n))) == len(visible_units(ROOT_TEXT)) + n
    # structured claim shapes: auto direction flip is waived to 1 unit; custom
    # summary edits add their own visible units; body-only change pays 1 unit and
    # leaves the claim disagreeing with the body.
    root_auto, child_auto = _claim_pair("claim_auto")
    pa = normalize_visible_claim(root_auto)
    ca = normalize_visible_claim(child_auto)
    b = claim_billing(pa["claim"], ca["claim"], parent_text_polarity=1.0, child_text_polarity=-1.0, text_edit_units=1)
    assert (b["total_edit_units"], b["waived_units"], b["charged_units"]) == (1, 1, 0)
    root_c, child_c = _claim_pair("claim_custom")
    pc = normalize_visible_claim(root_c)
    cc = normalize_visible_claim(child_c)
    b = claim_billing(pc["claim"], cc["claim"], parent_text_polarity=1.0, child_text_polarity=-1.0, text_edit_units=1)
    assert b["total_edit_units"] == 3 and b["custom_summary_units"] == 2 and b["waived_units"] == 1
    root_b, child_b = _claim_pair("claim_bodyonly")
    pb = normalize_visible_claim(root_b)
    cb = normalize_visible_claim(child_b)
    b = claim_billing(pb["claim"], cb["claim"], parent_text_polarity=1.0, child_text_polarity=-1.0, text_edit_units=1)
    assert b["total_edit_units"] == 1 and b["waived_units"] == 0
    assert cb["claim"]["impact_map"][lab.SYMBOL] == "UP"  # claim not flipped


# ---------------------------------------------------------------------------
# 2. Real isolated tiny matrix run: rows, invariants, reports
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def tiny_run(tmp_path_factory):
    base = tmp_path_factory.mktemp("balance-tiny")
    out = base / "out"
    work = base / "rooms"
    rc = lab.main([
        "--profile", "tiny", "--sections", "rates,scenarios,counter,longrun",
        "--out", str(out), "--workdir", str(work), "--keep-workdir",
    ])
    assert rc == 0
    data = json.loads((out / "results.json").read_text(encoding="utf-8"))
    return {"out": out, "work": work, "data": data}


def test_tiny_matrix_runs_without_errors_and_isolated_from_real_save(tiny_run):
    data = tiny_run["data"]
    meta = data["meta"]
    assert meta["scenario_errors"] == 0
    assert meta["scenario_runs"] >= 18
    assert meta["real_db_unchanged"] is True
    assert meta["real_db_before"] == meta["real_db_after"]
    assert meta["real_db_before"], "fingerprint must cover real save locations"
    rows = data["scenarios"]
    assert all(not r.get("error") for r in rows)
    # every row records effective rates + pricing version + promotion regime
    for r in rows:
        assert r["mutation_p"] == NEW_DEFAULT["mutation_p"]
        assert r["mutation_r"] == NEW_DEFAULT["mutation_r"]
        assert r["inspection_p"] == NEW_DEFAULT["inspection_p"]
        assert r["inspection_r"] == NEW_DEFAULT["inspection_r"]
        assert r["pricing_version"].startswith("cumulative-cents")
        assert r["rate_source"] in {"product_default", "env_injection", "product_default+promo_env", "env_injection+promo_env"}
        assert r["elapsed_s"] > 0
        if r["promo_regime"] == "prod":
            assert r["promo_base"] == 500.0 and r["promo_mult"] == 1.0
        else:
            assert r["promo_base"] == 1.0 and r["promo_mult"] == 0.5
        assert r["promo_source"] in {"product_default", "env_override"}


def test_tiny_matrix_counterfactuals_and_accounting(tiny_run):
    rows = tiny_run["data"]["scenarios"]
    by_key = {r["group_key"]: r for r in rows}
    # --- four counterfactuals at 1-unit edit --------------------------------
    none_r = by_key["counterfactual:none:none:prod"]
    assert none_r["trader_vs_hold"] == 0.0 and none_r["n_trades"] == 0 and none_r["fees_total"] == 0.0
    trade_r = by_key["counterfactual:trade_only:none:prod"]
    assert trade_r["n_trades"] >= 1 and trade_r["fees_total"] == 0.0
    assert trade_r["follower_actions"] == "SELL=0,BUY=0,HOLD=0,NONE=0"
    edit_r = by_key["counterfactual:edit_only:broadcast:prod"]
    # no trader trades -> vs_hold is exactly minus the trader's fees; abs includes mark-to-market
    assert edit_r["extraction_gross"] == 0.0
    assert edit_r["trader_vs_hold"] == pytest.approx(-edit_r["trader_fees"], abs=0.02)
    full_b = by_key["counterfactual:full:broadcast:prod"]
    assert full_b["mutation_fee"] == pytest.approx(0.10, abs=1e-9)
    assert full_b["promo_fee"] == 0.0
    if full_b["fake_attention"] == "pass":
        assert full_b["follower_actions"].startswith("SELL=3")
        assert full_b["extraction_gross"] > 0
        # flat round trip: vs_hold = gross extraction - trader fees
        assert full_b["trader_vs_hold"] == pytest.approx(full_b["extraction_gross"] - full_b["trader_fees"], abs=0.05)
    # --- paid promotion: real per-delivery pricing ---------------------------
    full_p = by_key["counterfactual:full:paid:prod"]
    assert full_p["fake_delivered"] == 3 and full_p["promo_fee"] == pytest.approx(3000.0, abs=1e-9)
    assert full_p["fees_total"] == pytest.approx(3000.0 + 0.10, abs=0.01)
    assert full_p["trader_vs_hold"] < 0  # 3 x 1000/delivery cannot be recovered at this book depth
    full_c = by_key["counterfactual:full:paid:cheap"]
    assert full_c["promo_fee"] == pytest.approx(4.5, abs=1e-9)
    assert full_c["trader_vs_hold"] > full_p["trader_vs_hold"]
    # --- attribution invariant: coalition net = trader vs-hold minus fees paid by other coalition actors
    for r in rows:
        if r["family"] == "counter":
            continue
        other = r["fees_total"] - r["trader_fees"]
        assert r["coalition_net"] == pytest.approx(r["trader_vs_hold"] - other, abs=0.06), r["group_key"]
        assert r["fees_total"] == pytest.approx(r["attacker_fees"] + r["defender_fees"], abs=1e-6)
    # --- edit size tiers use real cumulative charges -------------------------
    assert by_key["edit_size:edit80:paid:prod"]["mutation_fee"] == pytest.approx(2047.40, abs=1e-9)
    assert by_key["edit_size:edit80:paid:prod"]["edit_units_total"] == 80
    assert by_key["edit_size:edit16:broadcast:prod"]["mutation_fee"] == pytest.approx(3.59, abs=1e-9)


def test_tiny_matrix_claim_coop_multisource_and_counter_groups(tiny_run):
    rows = tiny_run["data"]["scenarios"]
    by_key = {r["group_key"]: r for r in rows}
    # structured claim: body-only flip still 1 unit but conflict/body keyword drives readers
    body = by_key["claim:claim_bodyonly:broadcast:prod"]
    assert body["edit_units_total"] == 1 and body["claim_waived_units"] == 0
    assert body["mutation_fee"] == pytest.approx(0.10, abs=1e-9)
    # cooperation: mutation fee is per-player cumulative -> 4x20 is ~1/89 of 1x80
    single80 = by_key["coop:single80:broadcast:prod"]
    coop4 = by_key["coop:coop4:broadcast:cheap"]
    assert single80["edit_units_total"] == 80 and single80["mutation_fee"] == pytest.approx(2047.40, abs=1e-9)
    assert coop4["edit_units_total"] == 80
    assert coop4["mutation_fee"] == pytest.approx(22.92, abs=0.02)
    assert coop4["mutation_fee"] < single80["mutation_fee"] / 10
    assert coop4["handoff_fee"] == pytest.approx(6.0, abs=1e-9)  # 1.5 + 2.0 + 2.5 at cheap handoffs
    assert coop4["fees_total"] == pytest.approx(coop4["mutation_fee"] + coop4["handoff_fee"], abs=0.02)
    other = coop4["fees_total"] - coop4["trader_fees"]
    assert coop4["coalition_net"] == pytest.approx(coop4["trader_vs_hold"] - other, abs=0.06)
    # multi-source: three independent cards each pay a fresh 1-unit first edit
    ms = by_key["multisource:sources3:broadcast:prod"]
    assert ms["source_count"] == 3 and ms["edit_units_total"] == 3
    assert ms["mutation_fee"] == pytest.approx(0.30, abs=1e-9)
    # counter: real inspection fees + post counter is another claim; prebunk costs zero inspection
    fake = by_key["counter:fake_only:broadcast:prod"]
    single = by_key["counter:after_single_window_bcast:broadcast:prod"]
    multi = by_key["counter:after_multi4_bcast:broadcast:prod"]
    before = by_key["counter:before_bcast:broadcast:prod"]
    assert fake["inspect_fee"] == 0.0 and fake["defender_fees"] == 0.0
    assert single["inspect_units"] == 16 and single["inspect_fee"] == pytest.approx(1.52, abs=1e-9)
    assert multi["inspect_units"] == 16 and multi["inspect_fee"] < single["inspect_fee"]
    assert multi["inspect_fee"] == pytest.approx(0.92, abs=1e-9)
    assert before["inspect_units"] == 0 and before["inspect_fee"] == 0.0
    for r in (single, multi, before):
        assert r["fees_total"] == pytest.approx(r["attacker_fees"] + r["defender_fees"], abs=1e-6)
        assert r["attacker_fees"] == pytest.approx(r["mutation_fee"], abs=1e-9)
        assert r["defender_fees"] == pytest.approx(r["inspect_fee"] + r["counter_fee"], abs=1e-6)
    if fake["fake_attention"] == "pass":
        assert fake["follower_actions"].startswith("SELL=3")
        # post-fake counter does not undo fills already made on the fake variant
        assert single["follower_actions"].startswith("SELL=3")
        assert single["trader_vs_hold"] == pytest.approx(fake["trader_vs_hold"], abs=0.05)
    # counter distribution has the same 40% collective attention gate as any broadcast
    if single["counter_attention"] == "pass":
        assert "HOLD=3" in single["counter_actions"]
    else:
        assert "NONE=3" in single["counter_actions"]
    if before["counter_attention"] == "pass" and before["fake_attention"] == "fail":
        assert "BUY=3" in before["counter_actions"]


def test_tiny_matrix_writes_csv_json_and_reports(tiny_run):
    out = tiny_run["out"]
    data = tiny_run["data"]
    for name in ("results.json", "scenarios.csv", "scenario_summary.csv", "rate_curves.csv", "affordability.csv",
                 "design24_gold_check.csv", "value_thresholds.csv", "longrun.csv", "REPORT.md", "费率与样局结果表.md"):
        path = out / name
        assert path.is_file() and path.stat().st_size > 0, name
    with (out / "scenarios.csv").open(encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == len(data["scenarios"])
    keys = [r["row_key"] for r in rows]
    assert len(keys) == len(set(keys)), "row_key must be unique for citation"
    assert all(r["group_key"] for r in rows)
    assert "effective" not in rows[0]  # effective rates are explicit p/r/version columns
    table = (out / "费率与样局结果表.md").read_text(encoding="utf-8")
    assert "有效费率" in table and "counterfactual:full:broadcast:prod" in table
    assert "生产" in table and "敏感性" in table
    report = (out / "REPORT.md").read_text(encoding="utf-8")
    assert "待产品决定" in report and "保留" in report
    assert "交易手续费为 0" in report
    # --from-json regenerates both Markdown documents without rerunning anything
    out2 = out.parent / "regen"
    assert lab.main(["--from-json", str(out / "results.json"), "--out", str(out2)]) == 0
    assert (out2 / "REPORT.md").read_text(encoding="utf-8") == report
    assert (out2 / "费率与样局结果表.md").read_text(encoding="utf-8") == table


def test_scenario_error_is_captured_in_row_not_raised(tmp_path):
    """A bad configuration yields an explicit error row; the matrix keeps going."""
    product = product_default_rates()
    before = lab.real_db_fingerprint()
    bad = _cfg("debug", "bad_edit_target", edit_target=999)
    row = run_scenario(bad, tmp_path / "rooms", product)
    assert row.get("error") and "unsupported edit target" in row["error"]
    assert row["group_key"].startswith("debug:bad_edit_target")
    assert lab.real_db_fingerprint() == before


# ---------------------------------------------------------------------------
# 3. Performance smoke (tiny profile; real SQLite rooms)
# ---------------------------------------------------------------------------


def test_perf_smoke_chain_concurrency_isolation_restart_ledger_and_bots(tmp_path):
    out = tmp_path / "perf"
    rc = lab.main(["--profile", "tiny", "--sections", "perf", "--out", str(out), "--workdir", str(tmp_path / "rooms"), "--keep-workdir"])
    assert rc == 0
    data = json.loads((out / "results.json").read_text(encoding="utf-8"))
    assert data["meta"]["real_db_unchanged"] is True
    perf = data["perf"]
    def rows(case):
        return [p for p in perf if p["case"] == case]
    def metric(case, name):
        hit = [p for p in rows(case) if p["metric"] == name]
        assert hit, f"missing perf metric {case}/{name}"
        return hit[0]

    # broadcast fan-out: 20 fans (+ seeded news users); per-recipient cost stays small
    b = metric("broadcast_fanout", "broadcast_ms")
    assert b["count"] >= 20 and 0 < b["value"] < 30_000
    assert metric("broadcast_fanout", "broadcast_per_recipient_ms")["value"] < 100
    assert metric("sequential_deliver", "deliver_per_recipient_ms")["value"] < 100

    # long chain + deep patch inspection: 1-char steps, 8-unit windows at deepest layers
    build = metric("long_chain", "chain_build_ms")
    assert build["count"] == 10 and build["value"] > 0
    assert metric("long_chain", "version_chain_read_ms")["value"] > 0
    recent = metric("deep_inspect", "inspect_recent_fee")
    oldest = metric("deep_inspect", "inspect_oldest_fee")
    assert recent["count"] == 8 and recent["value"] == pytest.approx(0.53, abs=1e-9)
    assert oldest["count"] == 8 and oldest["value"] == pytest.approx(0.53, abs=1e-9)
    assert "changed=True" in metric("deep_inspect", "inspect_recent_ms")["note"]
    assert "changed=True" in metric("deep_inspect", "inspect_oldest_ms")["note"]

    # concurrent mutations / inspections: all writers succeed under WAL + busy_timeout
    ce = metric("concurrent_edits", "elapsed_ms")
    assert "ok=4" in ce["note"] and "errors=0" in ce["note"] and ce["count"] == 4
    ci = metric("concurrent_inspections", "elapsed_ms")
    assert "ok=4" in ci["note"] and "errors=0" in ci["note"] and ci["count"] == 4
    assert metric("concurrent_edits", "total_fee")["value"] == pytest.approx(0.4, abs=1e-6)

    # multi-room isolation: same actor/card ids in two rooms keep fresh progress
    mr = metric("multi_room_isolation", "elapsed_ms")
    assert "ok=2" in mr["note"] and "errors=0" in mr["note"] and "each_room_progress_fresh=True" in mr["note"]

    # restart: quote survives, cumulative progress persists, replay is free, new window charges incrementally
    assert metric("restart_reconnect", "quote_after_restart_ok")["value"] == 1.0
    assert metric("restart_reconnect", "progress_persisted_after_restart")["value"] == 1.0
    assert metric("restart_reconnect", "inspection_replay_after_restart")["value"] == 0.0
    assert "replayed=True" in metric("restart_reconnect", "inspection_replay_after_restart")["note"]
    assert metric("restart_reconnect", "inspection_cumulative_after_restart")["value"] == pytest.approx(0.14, abs=1e-9)
    assert "units_before=4 units_after=6" in metric("restart_reconnect", "inspection_cumulative_after_restart")["note"]

    # ledger reconciliation: per-account ledger sums match snapshots; cash delta = -fees; shares conserved
    assert metric("ledger_consistency", "ledger_mismatch_accounts")["value"] == 0
    assert abs(metric("ledger_consistency", "cash_delta_plus_fees")["value"]) < 0.01
    assert abs(metric("ledger_consistency", "position_drift")["value"]) < 1e-6
    assert metric("ledger_consistency", "ledger_entries")["value"] > 50
    assert metric("ledger_consistency", "mutation_units")["value"] == 40
    assert metric("ledger_consistency", "inspection_units")["value"] == 30

    # many bots: 10 retail bots all receive paid delivery and react with real orders
    mb = metric("many_bots_reaction", "promote_and_react_ms")
    assert mb["count"] == 10 and mb["value"] > 0
    assert metric("many_bots_reaction", "bot_orders")["value"] == 10
    assert metric("many_bots_reaction", "per_bot_ms")["value"] < 2_000
