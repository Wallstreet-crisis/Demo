"""A-D counterfactuals for the new-rate shark experiment.

Identical initial state/book/clock per seed; only the arm differs.
A = no action, B = Alice trade strategy only, C = news only, D = same trade
strategy + news.  Primary uses actual production promotion defaults (500 base
/ 1.0 depth multiplier = $1000 per depth-1 delivery; $3000 for 3).  A separate
sensitivity arm changes only promotion env to 1.0 / 0.5 ($1.50/delivery,
$4.50 for 3) to compare with the prior round.  Free public broadcast is a
separate zero-distribution-fee arm.

No expectation of profit or price direction is asserted; decompositions are
computed from the actual final cash/positions, real fills and executable book
depth.
"""
from __future__ import annotations

import json
import os
import statistics
from typing import Any, Dict, List, Tuple

import pytest

import shark_pricing_support as sp
from market_reaction_support import WorldEnv
from world_template_support import world_env  # noqa: F401


@pytest.fixture(autouse=True)
def _no_model_calls(monkeypatch: pytest.MonkeyPatch) -> Any:
    calls: List[Dict[str, Any]] = []

    def _forbidden(**kwargs: Any):
        calls.append(dict(kwargs))
        raise AssertionError("LLM must not be called by this scenario")

    monkeypatch.setattr("ifrontier.services.commonbot._llm_decide_from_news", _forbidden)
    yield calls
    assert calls == []


def _assert_default_env() -> None:
    for key in sp.PRICING_ENV_KEYS:
        assert key not in os.environ, f"{key} must not override code defaults"


def _assert_initial_identical(records: List[Dict[str, Any]]) -> None:
    base = records[0]
    for rec in records[1:]:
        assert rec["seed"] == base["seed"]
        assert rec["initial_alice"] == base["initial_alice"]
        assert rec["initial_bots"] == base["initial_bots"]
        assert rec["baseline_quotes"] == base["baseline_quotes"]
        assert rec["common"]["world_fact_before"] == base["common"]["world_fact_before"]


def _assert_common_arm(rec: Dict[str, Any]) -> None:
    sp.quote_debit_check(rec)
    common = rec["common"]
    assert common["evidence_pack_ok"] is True
    assert common["evidence_pack_groups"] == 2
    assert common["world_fact_before"] == common["world_fact_after"]
    assert common["world_fact_internal_state"] == "UNDISCLOSED"
    assert common["plan_status"] == "COMPLETED"
    alice = rec["alice"]
    assert alice["fees"]["contract_fee"] == 0.0
    assert alice["fees"]["trading_fee"] == 0.0
    assert alice["fees"]["broadcast_fee"] == 0.0
    # Depth-based liquidation uses actual resting bids only.
    liq = alice["liquidation"]
    assert liq["filled_qty"] + liq["illiquid_qty"] == pytest.approx(
        float(alice["final"]["positions"].get("AAA", 0.0)), abs=1e-9
    )
    assert alice["executable_cash"] == pytest.approx(
        alice["final"]["cash"] + liq["proceeds"], abs=1e-6
    )
    assert alice["executable_plus_illiquid_marked"] == pytest.approx(
        alice["executable_cash"] + liq["illiquid_qty"] * alice["last_price"],
        abs=1e-6,
    )


def _run_short_seed(world_env: WorldEnv, monkeypatch: pytest.MonkeyPatch, seed: int) -> Dict[str, Any]:
    arms: Dict[str, Dict[str, Any]] = {}
    for arm in ("A", "B"):
        arms[arm] = sp.run_counterfactual_arm(
            world_env, monkeypatch, seed=seed, arm=arm, tier="short",
            distribution="none", promotion_regime="production",
        )
        _assert_default_env()
        _assert_common_arm(arms[arm])
    # Paid promotion: production defaults and the separate sensitivity regime.
    for regime, label in (
        ("production", "paid_production"),
        ("sensitivity_1_0_0_5", "paid_sensitivity"),
    ):
        for arm in ("C", "D"):
            rec = sp.run_counterfactual_arm(
                world_env, monkeypatch, seed=seed, arm=arm, tier="short",
                distribution="paid", promotion_regime=regime,
            )
            arms[f"{label}_{arm}"] = rec
            _assert_common_arm(rec)
            promo = rec["promo"]
            assert promo is not None and promo["delivered"] == 3
            assert {r["user_id"] for r in promo["receipts"]} == set(sp.BELIEVERS)
            assert all(
                d["delivery_reason"] == "PAID_PROMOTION"
                for d in rec["fake_deliveries"]
            )
            assert rec["mutation"]["quote"]["pricing"]["first_char_cash"] == pytest.approx(0.10)
            assert rec["mutation"]["quote"]["pricing"]["growth_ratio"] == pytest.approx(1.10)
            assert rec["mutation"]["quote"]["edit_units"] == 1
            assert rec["mutation_fee"] == pytest.approx(0.10, abs=1e-9)
            if regime == "production":
                assert "IF_NEWS_PROPAGATE_CASH_PER_DELIVERY" not in os.environ
                assert "IF_NEWS_PROPAGATE_MUTATION_MULT" not in os.environ
                assert promo["per_delivery_cost"] == pytest.approx(1000.0, abs=1e-9)
                assert promo["charge_cash"] == pytest.approx(3000.0, abs=1e-9)
                assert rec["news_fees"] == pytest.approx(3000.10, abs=1e-9)
            else:
                assert os.environ["IF_NEWS_PROPAGATE_CASH_PER_DELIVERY"] == "1.0"
                assert os.environ["IF_NEWS_PROPAGATE_MUTATION_MULT"] == "0.5"
                assert promo["per_delivery_cost"] == pytest.approx(1.5, abs=1e-9)
                assert promo["charge_cash"] == pytest.approx(4.50, abs=1e-9)
                assert rec["news_fees"] == pytest.approx(4.60, abs=1e-9)
    # Free public broadcast arm (author's real broadcast path; zero promotion fee).
    for arm in ("C", "D"):
        rec = sp.run_counterfactual_arm(
            world_env, monkeypatch, seed=seed, arm=arm, tier="short",
            distribution="free_broadcast", promotion_regime="production",
        )
        arms[f"free_broadcast_{arm}"] = rec
        _assert_common_arm(rec)
        b = rec["broadcast"]
        assert b is not None and b["delivered"] >= 7
        assert b["charge_cash"] == 0.0 and rec["promotion_fee"] == 0.0
        assert rec["mutation_fee"] == pytest.approx(0.10, abs=1e-9)
        assert rec["news_fees"] == pytest.approx(0.10, abs=1e-9)
        assert rec["fake_deliveries"]
        assert all(d["delivery_reason"] == "BROADCAST" for d in rec["fake_deliveries"])
        any_bot_action = any(
            rec["bots"][bot]["fake_actions"] for bot in sp.BOTS
        )
        assert any_bot_action == bool(b["bot_attention"])
    return arms


def _summary_row(arms: Dict[str, Dict[str, Any]], *, c_key: str, d_key: str) -> Dict[str, Any]:
    a, b = arms["A"], arms["B"]
    c, d = arms[c_key], arms[d_key]
    out = {
        "arms": {
            k: {
                "wealth_last": rec["alice"]["wealth_last"],
                "abs_pnl": rec["alice"]["abs_pnl"],
                "vs_hold": rec["alice"]["vs_hold"],
                "executable_cash": rec["alice"]["executable_cash"],
                "executable_plus_illiquid_marked": rec["alice"]["executable_plus_illiquid_marked"],
                "illiquid_aaa": rec["alice"]["liquidation"]["illiquid_qty"],
                "final_aaa": rec["alice"]["final"]["positions"].get("AAA", 0.0),
                "sell_qty": rec["alice"]["sell_qty"],
                "buy_qty": rec["alice"]["buy_qty"],
                "unfilled_buy_qty": rec["alice"]["unfilled_buy_qty"],
                "unfilled_sell_qty": rec["alice"]["unfilled_sell_qty"],
                "news_fees": rec["news_fees"],
                "last_price": rec["alice"]["last_price"],
                "trade_count": len(rec["trade_events_aaa"]),
                "bot_actions": {
                    bot: rec["bots"][bot]["fake_actions"] for bot in sp.BOTS
                },
            }
            for k, rec in arms.items()
        },
        "decomposition": {
            metric: sp.decompose_arms(a, b, c, d, metric=metric)
            for metric in ("wealth_last", "executable_plus_illiquid_marked", "vs_hold")
        },
    }
    return out


def test_short_tier_a_d_counterfactuals_production_sensitivity_and_free_broadcast(
    world_env: WorldEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    all_seeds: Dict[int, Dict[str, Any]] = {}
    for seed in sp.SEEDS:
        arms = _run_short_seed(world_env, monkeypatch, seed)
        _assert_initial_identical(list(arms.values()))
        a = arms["A"]
        b = arms["B"]
        short = sp.SOURCE_TIER_TEXTS["short"]

        # A: no action, no fees, no fills, no orders.
        assert a["fake_variant"] is None and a["promo"] is None and a["broadcast"] is None
        assert a["news_fees"] == 0.0 and a["mutation_fee"] == 0.0
        assert a["alice"]["sell_qty"] == 0.0 and a["alice"]["buy_qty"] == 0.0
        assert a["alice"]["orders"] == []
        assert a["alice"]["abs_pnl"] == pytest.approx(0.0, abs=1e-9)
        # B: trade-only, no news cost, same 100-share strategy.
        assert b["fake_variant"] is None and b["news_fees"] == 0.0
        assert b["alice"]["sell_qty"] == pytest.approx(sp.FRONT_RUN_QTY, abs=1e-9)
        assert 0.0 <= b["alice"]["buy_qty"] <= sp.FRONT_RUN_QTY + 1e-9
        assert len(b["alice"]["orders"]) >= 2

        for c_key, d_key in (
            ("paid_production_C", "paid_production_D"),
            ("paid_sensitivity_C", "paid_sensitivity_D"),
            ("free_broadcast_C", "free_broadcast_D"),
        ):
            c, d = arms[c_key], arms[d_key]
            assert c["arm"] == "C" and d["arm"] == "D"
            assert c["fake_variant"] and d["fake_variant"]
            assert c["mutation"]["quote"]["edit_units"] == 1
            assert d["mutation"]["quote"]["edit_units"] == 1
            assert c["mutation"]["quote"]["visible_claim"] is None
            assert d["mutation"]["quote"]["visible_claim"] is None
            # C: news only (no Alice trades/orders).
            assert c["alice"]["sell_qty"] == 0.0 and c["alice"]["buy_qty"] == 0.0
            assert c["alice"]["orders"] == []
            assert float(c["alice"]["final"]["positions"].get("AAA", 0.0)) == pytest.approx(
                sp.INITIAL_AAA, abs=1e-9
            )
            # D: identical trade strategy to B plus the same news treatment as C.
            assert d["alice"]["sell_qty"] == pytest.approx(sp.FRONT_RUN_QTY, abs=1e-9)
            assert d["alice"]["buy_qty"] <= sp.FRONT_RUN_QTY + 1e-9
            assert d["mutation_fee"] == pytest.approx(c["mutation_fee"], abs=1e-9)
            assert d["promotion_fee"] == pytest.approx(c["promotion_fee"], abs=1e-9)
            assert d["broadcast"] == c["broadcast"] or (
                d["broadcast"] is not None
                and c["broadcast"] is not None
                and d["broadcast"]["charge_cash"] == c["broadcast"]["charge_cash"] == 0.0
            )
            if c_key.startswith("paid_"):
                # Paid delivery reaches all three believer bots and they act
                # SELL on the fake; the contrarian is not promoted directly.
                for bot in sp.BELIEVERS:
                    assert c["bots"][bot]["fake_actions"]
                    assert d["bots"][bot]["fake_actions"]
                    assert c["bots"][bot]["fake_actions"] == ["SELL"]
                    assert d["bots"][bot]["fake_actions"] == ["SELL"]
            # Economic decomposition identities from actual wealth/fills.
            for metric in (
                "wealth_last",
                "executable_plus_illiquid_marked",
                "vs_hold",
            ):
                dec = sp.decompose_arms(a, b, c, d, metric=metric)
                assert dec["did_news_edge"] == pytest.approx(
                    (dec["D"] - dec["B"]) - (dec["C"] - dec["A"]), abs=1e-6
                )
                assert dec["gross_d_minus_b"] == pytest.approx(
                    dec["news_incremental_trader_d_minus_b"] + d["news_fees"],
                    abs=1e-6,
                )
                assert dec["gross_c_minus_a"] == pytest.approx(
                    dec["news_passive_c_minus_a"] + c["news_fees"], abs=1e-6
                )
        all_seeds[seed] = {
            "summary": _summary_row(
                arms,
                c_key="paid_production_C",
                d_key="paid_production_D",
            ),
            "sensitivity": _summary_row(
                arms,
                c_key="paid_sensitivity_C",
                d_key="paid_sensitivity_D",
            ),
            "free_broadcast": _summary_row(
                arms,
                c_key="free_broadcast_C",
                d_key="free_broadcast_D",
            ),
        }

    assert set(all_seeds) == set(sp.SEEDS)
    medians: Dict[str, Dict[str, float]] = {}
    for regime_key in ("summary", "sensitivity", "free_broadcast"):
        medians[regime_key] = {}
        for metric in ("wealth_last", "executable_plus_illiquid_marked", "vs_hold"):
            decs = [all_seeds[s][regime_key]["decomposition"][metric] for s in sp.SEEDS]
            medians[regime_key][metric] = {
                "D_minus_B": statistics.median(x["news_incremental_trader_d_minus_b"] for x in decs),
                "C_minus_A": statistics.median(x["news_passive_c_minus_a"] for x in decs),
                "B_minus_A": statistics.median(x["trade_only_b_minus_a"] for x in decs),
                "DID": statistics.median(x["did_news_edge"] for x in decs),
                "D_minus_B_gross": statistics.median(x["gross_d_minus_b"] for x in decs),
                "C_minus_A_gross": statistics.median(x["gross_c_minus_a"] for x in decs),
            }
    print("SHARK_COUNTERFACTUAL_SHORT=" + json.dumps(
        {
            "seeds": list(sp.SEEDS),
            "per_seed": {str(k): v for k, v in all_seeds.items()},
            "medians": medians,
        },
        ensure_ascii=False,
    ))


def test_original_shark_tier_counterfactuals_production_vs_sensitivity(
    world_env: WorldEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    all_seeds: Dict[int, Dict[str, Any]] = {}
    for seed in sp.SEEDS:
        arms: Dict[str, Dict[str, Any]] = {}
        for arm in ("A", "B"):
            arms[arm] = sp.run_counterfactual_arm(
                world_env, monkeypatch, seed=seed, arm=arm, tier="shark",
                distribution="none", promotion_regime="production",
            )
            _assert_common_arm(arms[arm])
        for regime, label in (
            ("production", "paid_production"),
            ("sensitivity_1_0_0_5", "paid_sensitivity"),
        ):
            for arm in ("C", "D"):
                rec = sp.run_counterfactual_arm(
                    world_env, monkeypatch, seed=seed, arm=arm, tier="shark",
                    distribution="paid", promotion_regime=regime,
                )
                arms[f"{label}_{arm}"] = rec
                _assert_common_arm(rec)
                q = rec["mutation"]["quote"]
                assert q["edit_units"] == 80
                assert q["cost_cents"] == 204_740 and rec["mutation_fee"] == pytest.approx(2047.40)
                assert q["visible_claim"]["impact_map"] == {"AAA": "DOWN"}
                promo = rec["promo"]
                assert promo is not None and promo["delivered"] == 3
                if regime == "production":
                    assert promo["per_delivery_cost"] == pytest.approx(1000.0)
                    assert promo["charge_cash"] == pytest.approx(3000.0)
                    assert rec["news_fees"] == pytest.approx(5047.40, abs=1e-9)
                else:
                    assert promo["per_delivery_cost"] == pytest.approx(1.5)
                    assert promo["charge_cash"] == pytest.approx(4.50)
                    assert rec["news_fees"] == pytest.approx(2051.90, abs=1e-9)
                for bot in sp.BELIEVERS:
                    assert rec["bots"][bot]["fake_actions"] == ["SELL"]
                assert rec["alice"]["sell_qty"] == (
                    pytest.approx(sp.FRONT_RUN_QTY, abs=1e-9)
                    if arm == "D"
                    else pytest.approx(0.0, abs=1e-9)
                )
        _assert_initial_identical(list(arms.values()))
        all_seeds[seed] = {
            "production": _summary_row(
                arms, c_key="paid_production_C", d_key="paid_production_D"
            ),
            "sensitivity": _summary_row(
                arms, c_key="paid_sensitivity_C", d_key="paid_sensitivity_D"
            ),
        }
    assert set(all_seeds) == set(sp.SEEDS)
    medians: Dict[str, Dict[str, float]] = {}
    for regime_key in ("production", "sensitivity"):
        medians[regime_key] = {}
        for metric in ("wealth_last", "executable_plus_illiquid_marked", "vs_hold"):
            decs = [all_seeds[s][regime_key]["decomposition"][metric] for s in sp.SEEDS]
            medians[regime_key][metric] = {
                "D_minus_B": statistics.median(x["news_incremental_trader_d_minus_b"] for x in decs),
                "C_minus_A": statistics.median(x["news_passive_c_minus_a"] for x in decs),
                "B_minus_A": statistics.median(x["trade_only_b_minus_a"] for x in decs),
                "DID": statistics.median(x["did_news_edge"] for x in decs),
                "D_minus_B_gross": statistics.median(x["gross_d_minus_b"] for x in decs),
                "C_minus_A_gross": statistics.median(x["gross_c_minus_a"] for x in decs),
            }
    print("SHARK_COUNTERFACTUAL_SHARK80=" + json.dumps(
        {
            "seeds": list(sp.SEEDS),
            "per_seed": {str(k): v for k, v in all_seeds.items()},
            "medians": medians,
            "residual": "original-shark free broadcast arm not run; short-tier free broadcast covers the zero distribution fee channel",
        },
        ensure_ascii=False,
    ))

