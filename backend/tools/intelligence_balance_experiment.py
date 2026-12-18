"""Design 24 balance lab (task-17): pricing/caste/multiplayer experiments + perf.

Run::

    E:\\CondaEnvs\\ifrontier\\python.exe backend/tools/intelligence_balance_experiment.py \
        --profile full --out 验收记录/情报费率与多人经济样局/experiments

Sections: (A) real pricing curves, affordability against real caste configs,
design-24 gold check, short-edit break-even thresholds; (B) real-market scenario
matrix on isolated rooms (counerfactuals, edit sizes 1/16/71/80, castes,
position sizes, liquidity, bot counts 3/7/13, structured-claim shapes,
cooperation chains, multi-source amplification, inspection/counter-evidence);
(C) fixed-strategy long run; (D) performance smoke (broadcast fan-out, long
version chain + deep patch inspection, concurrent edits/inspections, multi-room
isolation, restart persistence, ledger reconciliation, many-bot reactions).

All product code is read-only.  The room harness, story constants and runner
live in ``backend/tests/intelligence_balance_support.py`` (tests support) so
the same real runner is shared by this tool and the pytest suite.  Every row
records effective p/r/version and promotion env values; no paid model, no
network, no real save.  ``--from-json results.json`` regenerates only the
Markdown report from an existing run.

Injection points: ``_pricing_for(...).cumulative_cents`` for pure tables;
``NewsMutationService.quote_mutation/commit_mutation`` and
``quote_inspection/commit_inspection``; ``paid_promote_variant`` with
``legacy_reactor(runner)``; ``broadcast_variant_once`` +
``record_legacy_broadcast`` + ``run_broadcast_reaction`` (production path
behind POST /news/broadcast); ``CommonBotEmergencyRunner``;
``MarketMaker.tick_once`` + ``submit_limit_order`` + real ledger.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import platform
import random
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
for _p in (str(BACKEND / "src"), str(BACKEND / "tests"), str(BACKEND / "tools")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pytest  # noqa: E402

from intelligence_balance_support import (  # noqa: E402
    CLAIM_DOWN_AUTO, CLAIM_DOWN_CUSTOM, CLAIM_UP_AUTO, CLAIM_UP_CUSTOM, COUNTER_TEXT, DESIGN24_INSPECTION_GOLD,
    DESIGN24_MUTATION_GOLD, EPOCH, EXT, FAKE_1_TEXT, P0, PROMO_REGIMES, RATE_SPEC_BY_LABEL, RATE_SPECS, ROOT_TEXT,
    SEEDS_COOP, SEEDS_FULL, SEEDS_LONGRUN, SEEDS_SMOKE, SYMBOL, SCENARIO_COLUMNS, _MUTATION_ENV, _INSPECTION_ENV,
    _PROMO_ENV, _acct, _action_text, _actions, _broadcast, _clear_env, _edit_text, _env_scope, _first_actions,
    _iso, _last_price, _median, _mean, _no_llm, _promo_env, _promote, _quantile, _set_env, _trade_events, _ForbiddenLLM, at,
    build_scenario_configs, effective_rates, product_default_rates, real_db_fingerprint, run_scenario,
    summarize_scenarios,
)
from ifrontier.services.news_mutation_pricing import (  # noqa: E402
    INSPECTION_OP, MAX_CHARGEABLE_COST_CENTS, MAX_STORED_COST_CENTS, MUTATION_OP, _pricing_for,
)

RATE_GRID = [1, 2, 3, 5, 8, 10, 16, 20, 25, 30, 40, 45, 57, 60, 65, 69, 71, 79, 80, 96, 100, 120, 144, 337, 338, 423, 424, 4096, 8192]


# ---------------------------------------------------------------------------
# A. Pricing / affordability tables
# ---------------------------------------------------------------------------


def _safe_cash(cents: int) -> Any:
    """Render integer cents as cash; huge out-of-range values stay unrounded."""
    cents = int(cents)
    if cents > 10**15:
        return ">1e13_cash (beyond ledger/float range)"
    return round(cents / 100.0, 2)


def build_rate_tables() -> Dict[str, Any]:
    product = product_default_rates()
    curves: List[Dict[str, Any]] = []
    gold: List[Dict[str, Any]] = []
    thresholds: List[Dict[str, Any]] = []
    for spec in RATE_SPECS:
        eff = effective_rates(spec, product)
        with _env_scope(eff["env"], clear=_MUTATION_ENV + _INSPECTION_ENV):
            policies = {"MUTATE": _pricing_for(MUTATION_OP), "INSPECT": _pricing_for(INSPECTION_OP)}
            for op, policy in policies.items():
                public = policy.public()
                for n in RATE_GRID:
                    if n > policy.max_total_units:
                        continue
                    cents = policy.cumulative_cents(n)
                    marginal = policy.cost_cents(max(0, n - 1), n)
                    curves.append({
                        "rate_spec": spec["label"], "rate_source": eff["source"], "op": op,
                        "p": public["first_char_cash"], "r": public["growth_ratio"],
                        "pricing_version": public["version"], "units": n,
                        "cumulative_cents": int(cents), "cumulative_fee": _safe_cash(cents),
                        "marginal_cents": int(marginal), "marginal_fee": _safe_cash(marginal),
                        "chargeable": bool(cents <= MAX_CHARGEABLE_COST_CENTS and n <= policy.max_total_units),
                        "storable": bool(cents <= MAX_STORED_COST_CENTS and n <= policy.max_total_units),
                        "max_units": policy.max_units, "max_total_units": policy.max_total_units,
                    })
            if spec["label"] == "new_default":
                m_policy = _pricing_for(MUTATION_OP)
                i_policy = _pricing_for(INSPECTION_OP)
                for n, expected in DESIGN24_MUTATION_GOLD.items():
                    actual = round(m_policy.cumulative_cents(n) / 100.0, 2)
                    gold.append({"op": "MUTATE", "units": n, "design24_expected": expected, "actual": actual, "match": abs(actual - expected) < 0.005})
                for n, expected in DESIGN24_INSPECTION_GOLD.items():
                    actual = round(i_policy.cumulative_cents(n) / 100.0, 2)
                    gold.append({"op": "INSPECT", "units": n, "design24_expected": expected, "actual": actual, "match": abs(actual - expected) < 0.005})
            m_policy = _pricing_for(MUTATION_OP)
            i_policy = _pricing_for(INSPECTION_OP)
            for op, policy, targets in (("MUTATE", m_policy, (1, 16, 71, 80, 120)), ("INSPECT", i_policy, (1, 16, 32, 80))):
                for n in targets:
                    if n > policy.max_total_units:
                        continue
                    fee = policy.cost_cents(0, n) / 100.0
                    for qty in (100, 300, 1000, 3000):
                        thresholds.append({
                            "rate_spec": spec["label"], "op": op, "units": n, "fee": round(fee, 2),
                            "position_qty": qty, "required_move_per_share": round(fee / qty, 4),
                            "required_move_pct": round(fee / qty / P0 * 100.0, 4),
                        })
    from ifrontier.domain.players.caste import get_caste_config, list_caste_ids

    affordability: List[Dict[str, Any]] = []
    for spec in RATE_SPECS:
        eff = effective_rates(spec, product)
        with _env_scope(eff["env"], clear=_MUTATION_ENV + _INSPECTION_ENV):
            policies = {"MUTATE": _pricing_for(MUTATION_OP), "INSPECT": _pricing_for(INSPECTION_OP)}
            for caste in list_caste_ids():
                cfg = get_caste_config(caste)
                if cfg is None:
                    continue
                cash = float(cfg.initial_cash)
                for frac in (0.01, 0.10, 0.50, 1.0):
                    budget_cents = int(round(cash * frac * 100))
                    for op, policy in policies.items():
                        # Budgets are at most 1M cash; unit counts beyond 400 already
                        # exceed every budget for all configured ratios (1.06..2.0),
                        # so the search stays cheap and never hits huge powers.
                        lo, hi = 0, min(policy.max_total_units, 400)
                        while lo < hi:
                            mid = (lo + hi + 1) // 2
                            cents = policy.cumulative_cents(mid)
                            if cents <= budget_cents and cents <= MAX_CHARGEABLE_COST_CENTS:
                                lo = mid
                            else:
                                hi = mid - 1
                        n = lo
                        fee = policy.cumulative_cents(n) / 100.0
                        next_fee = policy.cost_cents(n, n + 1) / 100.0 if n < policy.max_total_units else None
                        affordability.append({
                            "rate_spec": spec["label"], "rate_source": eff["source"], "op": op,
                            "p": policy.public()["first_char_cash"], "r": policy.public()["growth_ratio"],
                            "caste": caste, "initial_cash": cash, "budget_fraction": frac,
                            "budget": round(cash * frac, 2), "max_units": n, "fee_at_max": round(fee, 2),
                            "next_unit_fee": round(next_fee, 2) if next_fee is not None else "",
                            "pct_of_cash_spent": round(fee / cash * 100.0, 4) if cash else 0.0,
                        })
    return {"curves": curves, "gold": gold, "thresholds": thresholds, "affordability": affordability}


# ---------------------------------------------------------------------------
# C. Fixed-strategy long run (4 rounds in one room; counterparty inventory)
# ---------------------------------------------------------------------------

LONGRUN_STRATEGIES = {
    "broadcast_1char": {"fake_dist": "broadcast", "edit_target": 1, "promo": "prod"},
    "paid_cheap_1char": {"fake_dist": "paid", "edit_target": 1, "promo": "cheap"},
    "broadcast_16char": {"fake_dist": "broadcast", "edit_target": 16, "promo": "prod"},
}
LONGRUN_ROUNDS = 4
LONGRUN_COLUMNS = [
    "strategy", "seed", "round", "gate_expected", "attention", "edit_target", "fake_dist", "promo_regime",
    "mut_fee", "promo_fee", "fees_round", "extraction_round", "net_round", "cumulative_net", "trader_cash",
    "trader_pos", "last_price", "bot_pos_sum", "n_trades_round", "follower_actions", "contrarian_action",
    "n_follower_judged", "elapsed_s", "error",
]


def run_longrun(workdir: Path, product: Dict[str, Any], strategy: str, seed: int, rounds: int = LONGRUN_ROUNDS) -> List[Dict[str, Any]]:
    from market_reaction_support import card, cohort, in_room, make_account, make_runner, package, prepare_room, setup_market
    from ifrontier.infra.sqlite.event_store import SqliteEventStore
    from ifrontier.infra.sqlite.orders import cancel_orders_by_account
    from ifrontier.services.market_maker import MarketMaker, MarketMakerConfig
    from ifrontier.services.matching import submit_limit_order
    from ifrontier.services.news import NewsService
    from ifrontier.services.news_mutation import NewsMutationService
    from world_template_support import WorldEnv

    spec = RATE_SPEC_BY_LABEL["new_default"]
    strat = LONGRUN_STRATEGIES[strategy]
    rows: List[Dict[str, Any]] = []
    started = time.time()
    mp = pytest.MonkeyPatch()
    run_dir = workdir / f"longrun-{strategy}-{seed}-{uuid.uuid4().hex[:6]}"
    env: Optional[WorldEnv] = None
    try:
        eff = effective_rates(spec, product, mp=mp)
        promo_base, promo_mult, _psrc = _promo_env(strat["promo"], mp=mp)
        env = WorldEnv(run_dir, mp)
        mp.setattr("ifrontier.services.commonbot._llm_decide_from_news", _no_llm)
        card_defs = [card(f"bank-rumor-r{r}", kind="RUMOR", text=ROOT_TEXT, symbols=(SYMBOL,), schedule_offset=100000, tags=["bank"]) for r in range(rounds)]
        room, card_map = prepare_room(env, package(card_defs), label=f"longrun-{strategy}-{seed}")
        setup_market(room, [(SYMBOL, "FINANCE", P0)])
        make_account(room, "user:editor1", cash=200_000.0, positions={SYMBOL: 1000.0}, news_user=True)
        make_account(room, "user:bank", cash=0.0, news_user=True)
        make_account(room, "user:lp", cash=5_000_000.0, positions={SYMBOL: 5000.0}, news_user=True)
        make_account(room, "mm:test", cash=1_000_000.0, positions={SYMBOL: 300.0}, owner_type="market_maker")
        bot_defs = [
            ("bot:bal:inst", 100_000.0, 300.0, "institution", "follow", 0.70, 1.15),
            ("bot:bal:ret1", 40_000.0, 100.0, "retail", "follow", 1.10, 0.90),
            ("bot:bal:ret2", 40_000.0, 100.0, "retail", "follow", 1.10, 0.90),
            ("bot:bal:contra", 80_000.0, 100.0, "retail", "contrarian", 0.90, 0.70),
        ]
        cohorts = []
        for bid, bcash, bqty, persona, mode, sens, risk in bot_defs:
            make_account(room, bid, cash=bcash, positions={SYMBOL: bqty}, owner_type="bot", news_user=True)
            cohorts.append(cohort(bid.replace("bot:bal:", "c_"), bid, persona=persona, judgment_mode=mode, rumor_sensitivity=sens, risk_appetite=risk))
        follower_ids = [b[0] for b in bot_defs if b[0] != "bot:bal:contra"]
        store, news, runner = make_runner(cohorts)
        with in_room(room):
            for bot in follower_ids:
                news.follow(follower_id=bot, followee_id="user:editor1")
        mm = MarketMaker(cfg=MarketMakerConfig(account_id="mm:test", spread_pct=0.02, min_qty=1.0))
        svc = NewsMutationService(news)
        random.seed(seed * 1000)
        cumulative_net = 0.0
        prev_trade_ids: set = set()
        for r in range(rounds):
            base = 100 + 200 * r
            gate_expected = round(random.Random(seed * 1000 + r).random(), 3)
            mp.setenv("IF_GAME_NOW_UTC", _iso(at(base + 10)))
            with in_room(room):
                mm.tick_once(now=at(base + 10), record_trace=True)
            with in_room(room):
                cancel_orders_by_account("user:lp")
                cancel_orders_by_account("user:editor1")
                submit_limit_order(account_id="user:lp", symbol=SYMBOL, side="BUY", price=9.90, quantity=300.0)
                submit_limit_order(account_id="user:lp", symbol=SYMBOL, side="SELL", price=10.10, quantity=300.0)
            trader_start = _acct(room, "user:editor1")
            mp.setenv("IF_GAME_NOW_UTC", _iso(at(base + 20)))
            with in_room(room):
                rid, _ = news.emit_variant(card_id=card_map[f"bank-rumor-r{r}"], author_id="user:bank", text=ROOT_TEXT, now=at(base + 20))
                news.deliver_variant(variant_id=str(rid), to_player_id="user:editor1", from_actor_id="user:bank", visibility_level="NORMAL", delivery_reason="INTELLIGENCE:root", now=at(base + 21))
            mp.setenv("IF_GAME_NOW_UTC", _iso(at(base + 30)))
            with in_room(room):
                submit_limit_order(account_id="user:editor1", symbol=SYMBOL, side="SELL", price=9.90, quantity=150.0)
            mp.setenv("IF_GAME_NOW_UTC", _iso(at(base + 35)))
            with in_room(room):
                q = svc.quote_mutation(parent_variant_id=str(rid), editor_id="user:editor1", new_text=_edit_text(strat["edit_target"]), now=at(base + 35))
                out = svc.commit_mutation(editor_id="user:editor1", new_text=_edit_text(strat["edit_target"]), parent_variant_id=str(rid), quote_id=q["quote_id"], max_spend_cash=10_000_000.0, now=at(base + 35))
            fake_id = str(out.new_variant_id)
            mut_fee = float(out.cost_cash)
            random.seed(seed * 1000 + r)  # gate / bot sizes are the first draws of the round
            mp.setenv("IF_GAME_NOW_UTC", _iso(at(base + 40)))
            promo_fee = 0.0
            if strat["fake_dist"] == "broadcast":
                _broadcast(room, news, store, runner, fake_id, "user:editor1", 500, at(base + 40))
            else:
                pres = _promote(room, news, store, runner, fake_id, "user:editor1", len(follower_ids), at(base + 40), f"lr:{strategy}:{seed}:{r}")
                promo_fee = float(pres.get("charge_cash") or 0.0)
            mp.setenv("IF_GAME_NOW_UTC", _iso(at(base + 50)))
            with in_room(room):
                submit_limit_order(account_id="user:editor1", symbol=SYMBOL, side="BUY", price=9.90, quantity=150.0)
            mp.setenv("IF_GAME_NOW_UTC", _iso(at(base + 60)))
            last = _last_price(room)
            events = _trade_events(room)
            new_events = [e for e in events if str(e.get("event_id")) not in prev_trade_ids]
            prev_trade_ids = {str(e.get("event_id")) for e in events}
            extraction = sum(float(e.get("quantity") or 0.0) * float(e.get("price") or 0.0) for e in new_events if str(e.get("sell_account_id")) == "user:editor1") - sum(float(e.get("quantity") or 0.0) * float(e.get("price") or 0.0) for e in new_events if str(e.get("buy_account_id")) == "user:editor1")
            fees_round = mut_fee + promo_fee
            trader = _acct(room, "user:editor1")
            # Round economic gain vs simply holding the start-of-round position to
            # the round-end last price; fees are already in trader cash, and any
            # unfilled buyback leaves the trader short of shares (marked at last).
            net_round = (trader["cash"] + trader["pos"] * last) - (trader_start["cash"] + trader_start["pos"] * last)
            cumulative_net += net_round
            bot_pos = sum(_acct(room, b)["pos"] for b in follower_ids + ["bot:bal:contra"])
            fac = _actions(room, follower_ids, [fake_id])
            cact = _actions(room, ["bot:bal:contra"], [fake_id])
            fcounts, _ = _first_actions(fac)
            ccounts, _ = _first_actions(cact)
            judged = fcounts["SELL"] + fcounts["BUY"] + fcounts["HOLD"]
            attention = "pass" if judged else "fail" if strat["fake_dist"] == "broadcast" else "na"
            rows.append({
                "strategy": strategy, "seed": seed, "round": r + 1, "gate_expected": gate_expected,
                "attention": attention, "edit_target": strat["edit_target"], "fake_dist": strat["fake_dist"],
                "promo_regime": strat["promo"], "mut_fee": round(mut_fee, 2), "promo_fee": round(promo_fee, 2),
                "fees_round": round(fees_round, 2), "extraction_round": round(extraction, 2),
                "net_round": round(net_round, 2), "cumulative_net": round(cumulative_net, 2),
                "trader_cash": round(trader["cash"], 2), "trader_pos": round(trader["pos"], 2),
                "last_price": round(last, 4), "bot_pos_sum": round(bot_pos, 2), "n_trades_round": len(new_events),
                "follower_actions": _action_text(fcounts), "contrarian_action": _action_text(ccounts),
                "n_follower_judged": judged, "elapsed_s": round(time.time() - started, 3),
            })
        return rows
    except Exception as exc:
        rows.append({"strategy": strategy, "seed": seed, "round": len(rows) + 1, "error": f"{type(exc).__name__}: {exc}", "elapsed_s": round(time.time() - started, 3)})
        return rows
    finally:
        if env is not None:
            try:
                env.cleanup()
            except Exception:
                pass
        try:
            mp.undo()
        except Exception:
            pass
        shutil.rmtree(run_dir, ignore_errors=True)


def run_longrun_suite(workdir: Path, product: Dict[str, Any], profile: str) -> List[Dict[str, Any]]:
    if profile == "tiny":
        seeds = (20261218,)
        strategies = ("broadcast_1char",)
    elif profile == "smoke":
        seeds = SEEDS_SMOKE
        strategies = ("broadcast_1char", "paid_cheap_1char")
    else:
        seeds = SEEDS_LONGRUN
        strategies = tuple(LONGRUN_STRATEGIES)
    rows: List[Dict[str, Any]] = []
    for strategy in strategies:
        for seed in seeds:
            part = run_longrun(workdir, product, strategy, seed)
            rows.extend(part)
            errs = [r for r in part if r.get("error")]
            print(f"[longrun] {strategy} seed={seed} rounds={len(part)} errors={len(errs)} {[e.get('error') for e in errs][:1]}", flush=True)
    return rows


# ---------------------------------------------------------------------------
# D. Performance smoke (real SQLite rooms; no real save)
# ---------------------------------------------------------------------------


def _perf_room(workdir: Path, mp: Any, label: str, cards: Sequence[Dict[str, Any]], room_id: Optional[str] = None):
    from market_reaction_support import package, prepare_room, setup_market
    from world_template_support import WorldEnv

    env = WorldEnv(workdir / f"perf-{label}-{uuid.uuid4().hex[:8]}", mp)
    room, card_map = prepare_room(env, package(cards), label=label, room_id=room_id)
    setup_market(room, [(SYMBOL, "FINANCE", P0)])
    return env, room, card_map


def _perf_row(case: str, scale: int, metric: str, value: float, unit: str = "ms", count: int = 1, note: str = "") -> Dict[str, Any]:
    return {"case": case, "scale": int(scale), "metric": metric, "value": round(float(value), 3), "unit": unit, "count": int(count), "note": note}


def _prepare_perf_env(workdir: Path, product: Dict[str, Any], label: str, cards: Sequence[Dict[str, Any]], promo: str = "prod"):
    mp = pytest.MonkeyPatch()
    eff = effective_rates(RATE_SPEC_BY_LABEL["new_default"], product, mp=mp)
    promo_base, promo_mult, _src = _promo_env(promo, mp=mp)
    env, room, card_map = _perf_room(workdir, mp, label, cards)
    mp.setattr("ifrontier.services.commonbot._llm_decide_from_news", _no_llm)
    return mp, env, room, card_map, eff, promo_base, promo_mult


def _base_cards(extra: Sequence[str] = ()):
    from market_reaction_support import card

    out = [card("base", kind="RUMOR", text=ROOT_TEXT, symbols=(SYMBOL,), schedule_offset=100000)]
    for i, name in enumerate(extra):
        out.append(card(name, kind="RUMOR", text=ROOT_TEXT, symbols=(SYMBOL,), schedule_offset=100000))
    return out


def perf_broadcast(workdir: Path, product: Dict[str, Any], scale: int) -> List[Dict[str, Any]]:
    from market_reaction_support import in_room, make_account
    from ifrontier.infra.sqlite.event_store import SqliteEventStore
    from ifrontier.services.news import NewsService

    mp, env, room, card_map, _eff, _pb, _pm = _prepare_perf_env(workdir, product, f"bcast{scale}", _base_cards(("base2",)))
    rows: List[Dict[str, Any]] = []
    try:
        with in_room(room):
            for i in range(scale):
                make_account(room, f"user:fan{i}", cash=0.0, news_user=True)
            make_account(room, "user:author", cash=0.0, news_user=True)
        news = NewsService(SqliteEventStore())
        with in_room(room):
            rid, _ = news.emit_variant(card_id=card_map["base"], author_id="user:author", text=ROOT_TEXT, now=at(100))
        t0 = time.perf_counter()
        with in_room(room):
            delivered, _ev, _rep = news.broadcast_variant_once(variant_id=str(rid), channel="PUBLIC", visibility_level="NORMAL", actor_id="user:author", limit_users=scale + 50, now=at(101))
        dt = (time.perf_counter() - t0) * 1000.0
        rows.append(_perf_row("broadcast_fanout", scale, "broadcast_ms", dt, "ms", int(delivered), f"broadcast_variant_once to all {delivered} news users; no bot reaction"))
        rows.append(_perf_row("broadcast_fanout", scale, "broadcast_per_recipient_ms", dt / max(1, int(delivered)), "ms", int(delivered)))
        news2 = NewsService(SqliteEventStore())
        with in_room(room):
            rid2, _ = news2.emit_variant(card_id=card_map["base2"], author_id="user:author", text=ROOT_TEXT, now=at(110))
        t0 = time.perf_counter()
        with in_room(room):
            for i in range(scale):
                news2.deliver_variant(variant_id=str(rid2), to_player_id=f"user:fan{i}", from_actor_id="user:author", visibility_level="NORMAL", delivery_reason="PAID_PROMOTION", now=at(111))
        dt = (time.perf_counter() - t0) * 1000.0
        rows.append(_perf_row("sequential_deliver", scale, "deliver_ms", dt, "ms", scale, "N sequential deliver_variant writes (no reaction)"))
        rows.append(_perf_row("sequential_deliver", scale, "deliver_per_recipient_ms", dt / max(1, scale), "ms", scale))
    finally:
        try:
            env.cleanup()
        except Exception:
            pass
        mp.undo()
        shutil.rmtree(env.tmp_path, ignore_errors=True)
    return rows


def perf_long_chain(workdir: Path, product: Dict[str, Any], depth: int) -> List[Dict[str, Any]]:
    from market_reaction_support import in_room, make_account
    from ifrontier.infra.sqlite.event_store import SqliteEventStore
    from ifrontier.services.news import NewsService
    from ifrontier.services.news_mutation import NewsMutationService
    from ifrontier.services.news_patch import visible_units

    mp, env, room, card_map, _eff, _pb, _pm = _prepare_perf_env(workdir, product, f"chain{depth}", _base_cards())
    rows: List[Dict[str, Any]] = []
    try:
        with in_room(room):
            make_account(room, "user:author", cash=0.0, news_user=True)
            make_account(room, "user:editor1", cash=1_000_000.0, news_user=True)
            for insp in ("user:inspector1", "user:inspector2"):
                make_account(room, insp, cash=50_000.0, news_user=True)
        news = NewsService(SqliteEventStore())
        svc = NewsMutationService(news)
        with in_room(room):
            rid, _ = news.emit_variant(card_id=card_map["base"], author_id="user:author", text=ROOT_TEXT, now=at(100))
            news.deliver_variant(variant_id=str(rid), to_player_id="user:editor1", from_actor_id="user:author", visibility_level="NORMAL", delivery_reason="INTELLIGENCE:root", now=at(101))
        parent = str(rid)
        t0 = time.perf_counter()
        for i in range(1, depth + 1):
            txt = ROOT_TEXT + EXT[:i]
            with in_room(room):
                q = svc.quote_mutation(parent_variant_id=parent, editor_id="user:editor1", new_text=txt, now=at(100 + i))
                out = svc.commit_mutation(editor_id="user:editor1", new_text=txt, parent_variant_id=parent, quote_id=q["quote_id"], max_spend_cash=10_000_000.0, now=at(100 + i))
            parent = str(out.new_variant_id)
        build_ms = (time.perf_counter() - t0) * 1000.0
        t0 = time.perf_counter()
        with in_room(room):
            chain = svc.version_chain(variant_id=parent, player_id="user:editor1")
        read_ms = (time.perf_counter() - t0) * 1000.0
        with in_room(room):
            for insp in ("user:inspector1", "user:inspector2"):
                news.deliver_variant(variant_id=parent, to_player_id=insp, from_actor_id="user:editor1", visibility_level="NORMAL", delivery_reason="INTELLIGENCE:forward", now=at(100 + depth + 1))
        n_units = len(visible_units(ROOT_TEXT + EXT[:depth]))
        specs = [("recent", "user:inspector1", 1, max(0, n_units - 8), 8), ("oldest", "user:inspector2", depth, len(visible_units(ROOT_TEXT)), 8)]
        rows.append(_perf_row("long_chain", depth, "chain_build_ms", build_ms, "ms", depth, f"quote+commit per 1-char step; total fee={q['cost_cash']}"))
        rows.append(_perf_row("long_chain", depth, "chain_build_per_step_ms", build_ms / max(1, depth), "ms", depth))
        rows.append(_perf_row("long_chain", depth, "version_chain_read_ms", read_ms, "ms", 1, f"chain entries={len(chain.get('chain') or chain.get('versions') or [])}"))
        for tag, insp, layer, start, length in specs:
            with in_room(room):
                t0 = time.perf_counter()
                iq = svc.quote_inspection(variant_id=parent, player_id=insp, layer=layer, window_start=start, window_length=length, now=at(100 + depth + 2))
                iout = svc.commit_inspection(variant_id=parent, player_id=insp, layer=layer, window_start=start, window_length=length, quote_id=iq["quote_id"], max_spend_cash=10_000_000.0, now=at(100 + depth + 2))
                dt = (time.perf_counter() - t0) * 1000.0
            rows.append(_perf_row("deep_inspect", depth, f"inspect_{tag}_ms", dt, "ms", 1, f"layer={layer} window=({start},{length}) units={iq['edit_units']} fee={iout.cost_cash} changed={iout.changed}"))
            rows.append(_perf_row("deep_inspect", depth, f"inspect_{tag}_fee", float(iout.cost_cash), "cash", int(iq["edit_units"]), f"window=({start},{length})"))
    finally:
        try:
            env.cleanup()
        except Exception:
            pass
        mp.undo()
        shutil.rmtree(env.tmp_path, ignore_errors=True)
    return rows


def perf_concurrent(workdir: Path, product: Dict[str, Any], n_threads: int) -> List[Dict[str, Any]]:
    from concurrent.futures import ThreadPoolExecutor
    from market_reaction_support import in_room, make_account
    from ifrontier.infra.sqlite.db import room_id_var
    from ifrontier.infra.sqlite.event_store import SqliteEventStore
    from ifrontier.services.news import NewsService
    from ifrontier.services.news_mutation import NewsMutationService

    mp, env, room, card_map, _eff, _pb, _pm = _prepare_perf_env(workdir, product, f"conc{n_threads}", _base_cards())
    rows: List[Dict[str, Any]] = []
    news = NewsService(SqliteEventStore())
    try:
        with in_room(room):
            make_account(room, "user:author", cash=0.0, news_user=True)
            for i in range(n_threads):
                make_account(room, f"user:editor{i}", cash=50_000.0, news_user=True)
                make_account(room, f"user:inspector{i}", cash=50_000.0, news_user=True)
            rid, _ = news.emit_variant(card_id=card_map["base"], author_id="user:author", text=ROOT_TEXT, now=at(100))
            for i in range(n_threads):
                news.deliver_variant(variant_id=str(rid), to_player_id=f"user:editor{i}", from_actor_id="user:author", visibility_level="NORMAL", delivery_reason="INTELLIGENCE:root", now=at(101))

        def do_edit(i: int):
            token = room_id_var.set(room)
            try:
                svc = NewsMutationService(news)
                q = svc.quote_mutation(parent_variant_id=str(rid), editor_id=f"user:editor{i}", new_text=FAKE_1_TEXT, now=at(160))
                out = svc.commit_mutation(editor_id=f"user:editor{i}", new_text=FAKE_1_TEXT, parent_variant_id=str(rid), quote_id=q["quote_id"], max_spend_cash=10_000_000.0, now=at(160))
                return ("ok", str(out.new_variant_id), float(out.cost_cash))
            except Exception as exc:
                return ("err", f"{type(exc).__name__}: {exc}", 0.0)
            finally:
                room_id_var.reset(token)

        t0 = time.perf_counter()
        with ThreadPoolExecutor(max_workers=n_threads) as ex:
            results = list(ex.map(do_edit, range(n_threads)))
        dt = (time.perf_counter() - t0) * 1000.0
        ok = [r for r in results if r[0] == "ok"]
        errs = [r[1] for r in results if r[0] == "err"]
        rows.append(_perf_row("concurrent_edits", n_threads, "elapsed_ms", dt, "ms", len(ok), f"ok={len(ok)} errors={len(errs)} sample_errors={errs[:2]}"))
        rows.append(_perf_row("concurrent_edits", n_threads, "total_fee", sum(r[2] for r in ok), "cash", len(ok)))
        if not ok:
            return rows
        fake_id = ok[0][1]
        with in_room(room):
            for i in range(n_threads):
                news.deliver_variant(variant_id=fake_id, to_player_id=f"user:inspector{i}", from_actor_id="user:editor0", visibility_level="NORMAL", delivery_reason="INTELLIGENCE:forward", now=at(161))

        def do_inspect(i: int):
            token = room_id_var.set(room)
            try:
                svc = NewsMutationService(news)
                start = 2 * i
                iq = svc.quote_inspection(variant_id=fake_id, player_id=f"user:inspector{i}", layer=1, window_start=start, window_length=2, now=at(170))
                iout = svc.commit_inspection(variant_id=fake_id, player_id=f"user:inspector{i}", layer=1, window_start=start, window_length=2, quote_id=iq["quote_id"], max_spend_cash=10_000_000.0, now=at(170))
                return ("ok", int(iq["edit_units"]), float(iout.cost_cash))
            except Exception as exc:
                return ("err", 0, 0.0, f"{type(exc).__name__}: {exc}")
            finally:
                room_id_var.reset(token)

        t0 = time.perf_counter()
        with ThreadPoolExecutor(max_workers=n_threads) as ex:
            iresults = list(ex.map(do_inspect, range(n_threads)))
        dt = (time.perf_counter() - t0) * 1000.0
        iok = [r for r in iresults if r[0] == "ok"]
        ierrs = [r[3] for r in iresults if r[0] == "err"]
        rows.append(_perf_row("concurrent_inspections", n_threads, "elapsed_ms", dt, "ms", len(iok), f"ok={len(iok)} errors={len(ierrs)} sample_errors={ierrs[:2]}"))
        rows.append(_perf_row("concurrent_inspections", n_threads, "total_fee", sum(r[2] for r in iok), "cash", len(iok)))
    finally:
        try:
            env.cleanup()
        except Exception:
            pass
        mp.undo()
        shutil.rmtree(env.tmp_path, ignore_errors=True)
    return rows


def perf_multi_room(workdir: Path, product: Dict[str, Any], n_rooms: int) -> List[Dict[str, Any]]:
    from concurrent.futures import ThreadPoolExecutor
    from market_reaction_support import in_room, make_account, package, prepare_room, setup_market
    from ifrontier.infra.sqlite.db import room_id_var
    from ifrontier.infra.sqlite.event_store import SqliteEventStore
    from ifrontier.services.news import NewsService
    from ifrontier.services.news_mutation import NewsMutationService
    from world_template_support import WorldEnv

    mp = pytest.MonkeyPatch()
    env: Optional[WorldEnv] = None
    rows: List[Dict[str, Any]] = []
    try:
        effective_rates(RATE_SPEC_BY_LABEL["new_default"], product, mp=mp)
        _promo_env("prod", mp=mp)
        env = WorldEnv(workdir / f"perf-multiroom-{uuid.uuid4().hex[:8]}", mp)
        mp.setattr("ifrontier.services.commonbot._llm_decide_from_news", _no_llm)
        rooms: List[str] = []
        for i in range(n_rooms):
            rid_room = f"multiroom-{i}"
            room, card_map = prepare_room(env, package(_base_cards()), label=f"multiroom-{i}", room_id=rid_room)
            setup_market(room, [(SYMBOL, "FINANCE", P0)])
            with in_room(room):
                make_account(room, "user:author", cash=0.0, news_user=True)
                make_account(room, "user:editor1", cash=50_000.0, news_user=True)
                make_account(room, "user:inspector1", cash=50_000.0, news_user=True)
                news = NewsService(SqliteEventStore())
                root, _ = news.emit_variant(card_id=card_map["base"], author_id="user:author", text=ROOT_TEXT, now=at(100))
                news.deliver_variant(variant_id=str(root), to_player_id="user:editor1", from_actor_id="user:author", visibility_level="NORMAL", delivery_reason="INTELLIGENCE:root", now=at(101))
            rooms.append(room)

        def work(room: str):
            token = room_id_var.set(room)
            try:
                news = NewsService(SqliteEventStore())
                svc = NewsMutationService(news)
                # find the root variant id from the room's news table
                from market_reaction_support import query
                root_id = str(query(room, "SELECT variant_id FROM news WHERE variant_id IS NOT NULL AND parent_variant_id IS NULL ORDER BY rowid LIMIT 1")[0]["variant_id"])
                with in_room(room):
                    q = svc.quote_mutation(parent_variant_id=root_id, editor_id="user:editor1", new_text=FAKE_1_TEXT, now=at(160))
                    out = svc.commit_mutation(editor_id="user:editor1", new_text=FAKE_1_TEXT, parent_variant_id=root_id, quote_id=q["quote_id"], max_spend_cash=10_000_000.0, now=at(160))
                    fake_id = str(out.new_variant_id)
                    news.deliver_variant(variant_id=fake_id, to_player_id="user:inspector1", from_actor_id="user:editor1", visibility_level="NORMAL", delivery_reason="INTELLIGENCE:forward", now=at(161))
                    iq = svc.quote_inspection(variant_id=fake_id, player_id="user:inspector1", layer=1, window_start=0, window_length=4, now=at(170))
                    iout = svc.commit_inspection(variant_id=fake_id, player_id="user:inspector1", layer=1, window_start=0, window_length=4, quote_id=iq["quote_id"], max_spend_cash=10_000_000.0, now=at(170))
                return ("ok", int(q["units_before"]), int(q["units_after"]), int(iq["units_before"]), int(iq["units_after"]), float(out.cost_cash), float(iout.cost_cash))
            except Exception as exc:
                return ("err", f"{type(exc).__name__}: {exc}")
            finally:
                room_id_var.reset(token)

        t0 = time.perf_counter()
        with ThreadPoolExecutor(max_workers=len(rooms)) as ex:
            results = list(ex.map(work, rooms))
        dt = (time.perf_counter() - t0) * 1000.0
        ok = [r for r in results if r[0] == "ok"]
        errs = [r[1] for r in results if r[0] == "err"]
        fresh_ok = all(r[1] == 0 and r[2] == 1 and r[3] == 0 and r[4] == 4 for r in ok)
        rows.append(_perf_row("multi_room_isolation", n_rooms, "elapsed_ms", dt, "ms", len(ok), f"ok={len(ok)} errors={len(errs)} each_room_progress_fresh={fresh_ok} tuples={ok}"))
        rows.append(_perf_row("multi_room_isolation", n_rooms, "total_fee", sum(r[5] + r[6] for r in ok), "cash", len(ok)))
    finally:
        if env is not None:
            try:
                env.cleanup()
            except Exception:
                pass
        try:
            mp.undo()
        except Exception:
            pass
        shutil.rmtree(env.tmp_path, ignore_errors=True) if env is not None else None
    return rows


def perf_restart(workdir: Path, product: Dict[str, Any]) -> List[Dict[str, Any]]:
    from market_reaction_support import in_room, make_account, query
    from ifrontier.infra.sqlite.event_store import SqliteEventStore
    from ifrontier.services.news import NewsService
    from ifrontier.services.news_mutation import NewsMutationService

    mp, env, room, card_map, _eff, _pb, _pm = _prepare_perf_env(workdir, product, "restart", _base_cards())
    rows: List[Dict[str, Any]] = []
    try:
        with in_room(room):
            make_account(room, "user:author", cash=0.0, news_user=True)
            make_account(room, "user:editor1", cash=50_000.0, news_user=True)
            make_account(room, "user:inspector1", cash=50_000.0, news_user=True)
        news = NewsService(SqliteEventStore())
        svc = NewsMutationService(news)
        with in_room(room):
            root, _ = news.emit_variant(card_id=card_map["base"], author_id="user:author", text=ROOT_TEXT, now=at(100))
            news.deliver_variant(variant_id=str(root), to_player_id="user:editor1", from_actor_id="user:author", visibility_level="NORMAL", delivery_reason="INTELLIGENCE:root", now=at(101))
            q1 = svc.quote_mutation(parent_variant_id=str(root), editor_id="user:editor1", new_text=FAKE_1_TEXT, now=at(160))
            o1 = svc.commit_mutation(editor_id="user:editor1", new_text=FAKE_1_TEXT, parent_variant_id=str(root), quote_id=q1["quote_id"], max_spend_cash=10_000_000.0, now=at(160))
            fake_id = str(o1.new_variant_id)
            news.deliver_variant(variant_id=fake_id, to_player_id="user:inspector1", from_actor_id="user:editor1", visibility_level="NORMAL", delivery_reason="INTELLIGENCE:forward", now=at(161))
            iq1 = svc.quote_inspection(variant_id=fake_id, player_id="user:inspector1", layer=1, window_start=0, window_length=4, now=at(162))
            io1 = svc.commit_inspection(variant_id=fake_id, player_id="user:inspector1", layer=1, window_start=0, window_length=4, quote_id=iq1["quote_id"], max_spend_cash=10_000_000.0, now=at(162))
            # quote for a follow-up edit stays valid across the restart
            second_text = FAKE_1_TEXT + EXT[:1]
            q2 = svc.quote_mutation(parent_variant_id=fake_id, editor_id="user:editor1", new_text=second_text, now=at(170))
        t0 = time.perf_counter()
        env.restart_room(room)
        reopen_ms = (time.perf_counter() - t0) * 1000.0
        rows.append(_perf_row("restart_reconnect", 1, "reopen_ms", reopen_ms, "ms", 1, "close_connection + RoomEngine.initialize_db"))
        try:
            with in_room(room):
                o2 = svc.commit_mutation(editor_id="user:editor1", new_text=second_text, parent_variant_id=fake_id, quote_id=q2["quote_id"], max_spend_cash=10_000_000.0, now=at(170))
            rows.append(_perf_row("restart_reconnect", 1, "quote_after_restart_ok", 1, "bool", 1, f"units_before={o2.units_before} units_after={o2.units_after} fee={o2.cost_cash}"))
            rows.append(_perf_row("restart_reconnect", 1, "progress_persisted_after_restart", 1, "bool", 1, f"second edit units_before={o2.units_before} (fresh would be 0)"))
        except Exception as exc:
            rows.append(_perf_row("restart_reconnect", 1, "quote_after_restart_ok", 0, "bool", 1, f"{type(exc).__name__}: {exc}"))
        with in_room(room):
            iq2 = svc.quote_inspection(variant_id=fake_id, player_id="user:inspector1", layer=1, window_start=0, window_length=4, now=at(175))
            io2 = svc.commit_inspection(variant_id=fake_id, player_id="user:inspector1", layer=1, window_start=0, window_length=4, quote_id=iq2["quote_id"], max_spend_cash=10_000_000.0, now=at(175))
        rows.append(_perf_row("restart_reconnect", 1, "inspection_replay_after_restart", float(io2.cost_cash), "cash", int(iq2["edit_units"]), f"replayed={io2.replayed} units_before={io2.units_before} units_after={io2.units_after} (existing purchase should be free)"))
        with in_room(room):
            iq3 = svc.quote_inspection(variant_id=fake_id, player_id="user:inspector1", layer=1, window_start=4, window_length=2, now=at(176))
            io3 = svc.commit_inspection(variant_id=fake_id, player_id="user:inspector1", layer=1, window_start=4, window_length=2, quote_id=iq3["quote_id"], max_spend_cash=10_000_000.0, now=at(176))
        rows.append(_perf_row("restart_reconnect", 1, "inspection_cumulative_after_restart", float(io3.cost_cash), "cash", int(iq3["edit_units"]), f"units_before={io3.units_before} units_after={io3.units_after} fee={io3.cost_cash} (cumulative coverage persisted)"))
    finally:
        try:
            env.cleanup()
        except Exception:
            pass
        mp.undo()
        shutil.rmtree(env.tmp_path, ignore_errors=True)
    return rows


def perf_ledger(workdir: Path, product: Dict[str, Any]) -> List[Dict[str, Any]]:
    from market_reaction_support import cohort, in_room, make_account, make_runner, query
    from ifrontier.infra.sqlite.event_store import SqliteEventStore
    from ifrontier.services.market_maker import MarketMaker, MarketMakerConfig
    from ifrontier.services.matching import submit_limit_order
    from ifrontier.services.news import NewsService
    from ifrontier.services.news_mutation import NewsMutationService

    mp, env, room, card_map, _eff, _pb, _pm = _prepare_perf_env(workdir, product, "ledger", _base_cards(), promo="cheap")
    rows: List[Dict[str, Any]] = []
    try:
        init_cash = {
            "user:author": 0.0, "user:editor1": 200_000.0, "user:inspector1": 50_000.0,
            "user:lp": 5_000_000.0, "mm:test": 1_000_000.0,
            "bot:led:inst": 100_000.0, "bot:led:ret1": 40_000.0, "bot:led:ret2": 40_000.0, "bot:led:contra": 80_000.0,
        }
        init_pos = {"user:lp": 5000.0, "mm:test": 300.0, "bot:led:inst": 300.0, "bot:led:ret1": 100.0, "bot:led:ret2": 100.0, "bot:led:contra": 100.0}
        started = time.time()
        with in_room(room):
            make_account(room, "user:author", cash=0.0, news_user=True)
            make_account(room, "user:editor1", cash=init_cash["user:editor1"], news_user=True)
            make_account(room, "user:inspector1", cash=init_cash["user:inspector1"], news_user=True)
            make_account(room, "user:lp", cash=init_cash["user:lp"], positions={SYMBOL: init_pos["user:lp"]}, news_user=True)
            make_account(room, "mm:test", cash=init_cash["mm:test"], positions={SYMBOL: init_pos["mm:test"]}, owner_type="market_maker")
            bot_defs = [
                ("bot:led:inst", "institution", "follow", 0.70, 1.15),
                ("bot:led:ret1", "retail", "follow", 1.10, 0.90),
                ("bot:led:ret2", "retail", "follow", 1.10, 0.90),
                ("bot:led:contra", "retail", "contrarian", 0.90, 0.70),
            ]
            cohorts = []
            for bid, persona, mode, sens, risk in bot_defs:
                make_account(room, bid, cash=init_cash[bid], positions={SYMBOL: init_pos[bid]}, owner_type="bot", news_user=True)
                cohorts.append(cohort(bid.replace("bot:led:", "cl_"), bid, persona=persona, judgment_mode=mode, rumor_sensitivity=sens, risk_appetite=risk))
            store, news, runner = make_runner(cohorts)
            for bid in ("bot:led:inst", "bot:led:ret1", "bot:led:ret2", "bot:led:contra"):
                news.follow(follower_id=bid, followee_id="user:editor1")
            mm = MarketMaker(cfg=MarketMakerConfig(account_id="mm:test", spread_pct=0.02, min_qty=1.0))
            mm.tick_once(now=at(110), record_trace=True)
            submit_limit_order(account_id="user:lp", symbol=SYMBOL, side="BUY", price=9.90, quantity=300.0)
            submit_limit_order(account_id="user:lp", symbol=SYMBOL, side="SELL", price=10.10, quantity=300.0)
            root, _ = news.emit_variant(card_id=card_map["base"], author_id="user:author", text=ROOT_TEXT, now=at(120))
            news.deliver_variant(variant_id=str(root), to_player_id="user:editor1", from_actor_id="user:author", visibility_level="NORMAL", delivery_reason="INTELLIGENCE:root", now=at(121))
        news = NewsService(SqliteEventStore())
        svc = NewsMutationService(news)
        chain_ids: List[str] = []
        parent = str(root)
        mut_fee = 0.0
        for i in range(1, 41):
            txt = ROOT_TEXT + EXT[:i]
            with in_room(room):
                q = svc.quote_mutation(parent_variant_id=parent, editor_id="user:editor1", new_text=txt, now=at(130 + i))
                out = svc.commit_mutation(editor_id="user:editor1", new_text=txt, parent_variant_id=parent, quote_id=q["quote_id"], max_spend_cash=10_000_000.0, now=at(130 + i))
            mut_fee += float(out.cost_cash)
            parent = str(out.new_variant_id)
            chain_ids.append(parent)
        final_id = chain_ids[-1]
        # deliver final to inspector1 so it can pay-inspect; 10 different layers, 3 units each
        with in_room(room):
            news.deliver_variant(variant_id=final_id, to_player_id="user:inspector1", from_actor_id="user:editor1", visibility_level="NORMAL", delivery_reason="INTELLIGENCE:forward", now=at(180))
        insp_fee = 0.0
        from ifrontier.services.news_patch import visible_units
        final_len = len(visible_units(ROOT_TEXT + EXT[:40]))
        for k in range(1, 11):
            changed_pos = final_len - k
            start = max(0, changed_pos - 2)
            length = min(3, final_len - start)
            with in_room(room):
                iq = svc.quote_inspection(variant_id=final_id, player_id="user:inspector1", layer=k, window_start=start, window_length=length, now=at(190 + k))
                io = svc.commit_inspection(variant_id=final_id, player_id="user:inspector1", layer=k, window_start=start, window_length=length, quote_id=iq["quote_id"], max_spend_cash=10_000_000.0, now=at(190 + k))
            insp_fee += float(io.cost_cash)
        promo_fee = 0.0
        for j, vid in enumerate(chain_ids[-3:]):
            res = _promote(room, news, store, runner, vid, "user:editor1", 3, at(300 + 10 * j), f"ledger:{j}")
            promo_fee += float(res.get("charge_cash") or 0.0)
        elapsed_ms = (time.time() - started) * 1000.0
        # -- reconcile ledger vs snapshots -----------------------------------
        all_accounts = list(init_cash)
        snaps = {acc: _acct(room, acc) for acc in all_accounts}
        ledger_rows = query(room, "SELECT account_id, asset_type, delta, symbol FROM ledger_entries")
        cash_ledger: Dict[str, float] = defaultdict(float)
        for lr in ledger_rows:
            if str(lr["asset_type"]).upper() == "CASH":
                cash_ledger[str(lr["account_id"]).lower()] += float(lr["delta"])
        mismatches = []
        for acc in all_accounts:
            delta = snaps[acc]["cash"] - init_cash[acc]
            if abs(delta - cash_ledger.get(acc.lower(), 0.0)) > 1e-6:
                mismatches.append((acc, round(delta, 4), round(cash_ledger.get(acc.lower(), 0.0), 4)))
        total_cash_delta = sum(snaps[a]["cash"] - init_cash[a] for a in all_accounts)
        fees_total = mut_fee + insp_fee + promo_fee
        pos_initial = sum(init_pos.values())
        pos_final = sum(snaps[a]["pos"] for a in all_accounts)
        n_trades = len(_trade_events(room))
        n_ledger = len(ledger_rows)
        db_kb = 0.0
        try:
            pc = int(query(room, "PRAGMA page_count")[0]["page_count"])
            ps = int(query(room, "PRAGMA page_size")[0]["page_size"])
            db_kb = pc * ps / 1024.0
        except Exception:
            pass
        rows.append(_perf_row("ledger_consistency", 1, "elapsed_ms", elapsed_ms, "ms", 1, "chain40 + 10 inspections + 3 promotions"))
        rows.append(_perf_row("ledger_consistency", 1, "ledger_mismatch_accounts", len(mismatches), "count", len(all_accounts), f"mismatches={mismatches}"))
        rows.append(_perf_row("ledger_consistency", 1, "cash_delta_plus_fees", total_cash_delta + fees_total, "cash", len(all_accounts), f"sum cash delta={total_cash_delta:.2f}; fees={fees_total:.2f}"))
        rows.append(_perf_row("ledger_consistency", 1, "position_drift", pos_final - pos_initial, "shares", len(all_accounts), f"initial={pos_initial} final={pos_final}"))
        rows.append(_perf_row("ledger_consistency", 1, "ledger_entries", n_ledger, "count", n_ledger))
        rows.append(_perf_row("ledger_consistency", 1, "trades", n_trades, "count", n_trades))
        rows.append(_perf_row("ledger_consistency", 1, "room_db_kb", db_kb, "kb", 1))
        rows.append(_perf_row("ledger_consistency", 1, "mutation_units", 40, "units", 40, f"mutation_fee={mut_fee:.2f}"))
        rows.append(_perf_row("ledger_consistency", 1, "inspection_units", 30, "units", 10, f"inspect_fee={insp_fee:.2f}"))
    finally:
        try:
            env.cleanup()
        except Exception:
            pass
        mp.undo()
        shutil.rmtree(env.tmp_path, ignore_errors=True)
    return rows


def perf_many_bots(workdir: Path, product: Dict[str, Any], n_bots: int) -> List[Dict[str, Any]]:
    from market_reaction_support import cohort, in_room, make_account, make_runner, query
    from ifrontier.infra.sqlite.event_store import SqliteEventStore
    from ifrontier.services.market_maker import MarketMaker, MarketMakerConfig
    from ifrontier.services.matching import submit_limit_order
    from ifrontier.services.news import NewsService
    from ifrontier.services.news_mutation import NewsMutationService

    mp, env, room, card_map, _eff, _pb, _pm = _prepare_perf_env(workdir, product, f"bots{n_bots}", _base_cards(), promo="cheap")
    rows: List[Dict[str, Any]] = []
    try:
        with in_room(room):
            make_account(room, "user:author", cash=0.0, news_user=True)
            make_account(room, "user:editor1", cash=200_000.0, news_user=True)
            make_account(room, "user:lp", cash=5_000_000.0, positions={SYMBOL: 5000.0}, news_user=True)
            make_account(room, "mm:test", cash=1_000_000.0, positions={SYMBOL: 300.0}, owner_type="market_maker")
            cohorts = []
            bot_ids = []
            for i in range(n_bots):
                bid = f"bot:perf:{i}"
                make_account(room, bid, cash=40_000.0, positions={SYMBOL: 100.0}, owner_type="bot", news_user=True)
                cohorts.append(cohort(f"c_perf_{i}", bid, persona="retail", judgment_mode="follow", rumor_sensitivity=1.10, risk_appetite=0.90))
                bot_ids.append(bid)
            store, news, runner = make_runner(cohorts)
            for bid in bot_ids:
                news.follow(follower_id=bid, followee_id="user:editor1")
            mm = MarketMaker(cfg=MarketMakerConfig(account_id="mm:test", spread_pct=0.02, min_qty=1.0))
            mm.tick_once(now=at(110), record_trace=True)
            submit_limit_order(account_id="user:lp", symbol=SYMBOL, side="BUY", price=9.90, quantity=300.0)
            submit_limit_order(account_id="user:lp", symbol=SYMBOL, side="SELL", price=10.10, quantity=300.0)
            root, _ = news.emit_variant(card_id=card_map["base"], author_id="user:author", text=ROOT_TEXT, now=at(120))
            news.deliver_variant(variant_id=str(root), to_player_id="user:editor1", from_actor_id="user:author", visibility_level="NORMAL", delivery_reason="INTELLIGENCE:root", now=at(121))
        svc = NewsMutationService(news)
        with in_room(room):
            q = svc.quote_mutation(parent_variant_id=str(root), editor_id="user:editor1", new_text=FAKE_1_TEXT, now=at(160))
            out = svc.commit_mutation(editor_id="user:editor1", new_text=FAKE_1_TEXT, parent_variant_id=str(root), quote_id=q["quote_id"], max_spend_cash=10_000_000.0, now=at(160))
        fake_id = str(out.new_variant_id)
        t0 = time.perf_counter()
        res = _promote(room, news, store, runner, fake_id, "user:editor1", n_bots, at(170), f"manybots:{n_bots}:{uuid.uuid4().hex[:6]}")
        dt = (time.perf_counter() - t0) * 1000.0
        delivered = int(res.get("delivered") or 0)
        n_trades = len([e for e in _trade_events(room) if str(e.get("sell_account_id", "")).startswith("bot:perf:")])
        n_orders = int(query(room, "SELECT COUNT(*) AS n FROM orders WHERE account_id LIKE 'bot:perf:%'")[0]["n"])
        db_kb = 0.0
        try:
            pc = int(query(room, "PRAGMA page_count")[0]["page_count"])
            ps = int(query(room, "PRAGMA page_size")[0]["page_size"])
            db_kb = pc * ps / 1024.0
        except Exception:
            pass
        rows.append(_perf_row("many_bots_reaction", n_bots, "promote_and_react_ms", dt, "ms", delivered, f"paid promotion cheap 1.0/0.5; delivered={delivered}"))
        rows.append(_perf_row("many_bots_reaction", n_bots, "per_bot_ms", dt / max(1, delivered), "ms", delivered, f"orders={n_orders} bot_sell_trades={n_trades}"))
        rows.append(_perf_row("many_bots_reaction", n_bots, "bot_orders", n_orders, "count", n_bots))
        rows.append(_perf_row("many_bots_reaction", n_bots, "room_db_kb", db_kb, "kb", 1))
    finally:
        try:
            env.cleanup()
        except Exception:
            pass
        mp.undo()
        shutil.rmtree(env.tmp_path, ignore_errors=True)
    return rows


def run_perf_suite(workdir: Path, product: Dict[str, Any], profile: str) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    small = profile in ("smoke", "tiny")
    bcast_scales = (20,) if small else (100, 300)
    chain_depths = (10,) if small else (30, 60, 80)
    bot_counts = (10,) if profile == "tiny" else ((20,) if profile == "smoke" else (20, 50, 100))
    n_conc = 4 if small else 6
    n_rooms = 2 if small else 3
    for n in bcast_scales:
        rows.extend(perf_broadcast(workdir, product, n)); print(f"[perf] broadcast {n}", flush=True)
    for d in chain_depths:
        rows.extend(perf_long_chain(workdir, product, d)); print(f"[perf] chain {d}", flush=True)
    rows.extend(perf_concurrent(workdir, product, n_conc)); print("[perf] concurrent", flush=True)
    rows.extend(perf_multi_room(workdir, product, n_rooms)); print("[perf] multiroom", flush=True)
    rows.extend(perf_restart(workdir, product)); print("[perf] restart", flush=True)
    rows.extend(perf_ledger(workdir, product)); print("[perf] ledger", flush=True)
    for n in bot_counts:
        rows.extend(perf_many_bots(workdir, product, n)); print(f"[perf] many bots {n}", flush=True)
    return rows


# ---------------------------------------------------------------------------
# Report helpers
# ---------------------------------------------------------------------------


def _md_table(headers: Sequence[str], rows: Iterable[Sequence[Any]]) -> str:
    out = ["| " + " | ".join(str(h) for h in headers) + " |", "| " + " | ".join("---" for _ in headers) + " |"]
    for row in rows:
        out.append("| " + " | ".join("" if v is None else str(v) for v in row) + " |")
    return "\n".join(out)


def _get(summary: Sequence[Dict[str, Any]], family: str, label: str, dist: Optional[str] = None, promo: Optional[str] = None) -> Optional[Dict[str, Any]]:
    for row in summary:
        if row["family"] != family or row["label"] != label:
            continue
        if dist is not None and row["fake_dist"] != dist:
            continue
        if promo is not None and row["promo_regime"] != promo:
            continue
        return row
    return None


def _fmt(v: Any, nd: int = 2) -> str:
    if v is None:
        return "-"
    try:
        return f"{float(v):,.{nd}f}"
    except (TypeError, ValueError):
        return str(v)


def summarize_perf(perf_rows: Sequence[Dict[str, Any]]) -> List[str]:
    lines = ["| case | scale | metric | value | unit | count | note |", "| --- | ---: | --- | ---: | --- | ---: | --- |"]
    for row in perf_rows:
        lines.append(f"| {row['case']} | {row['scale']} | {row['metric']} | {_fmt(row['value'], 3)} | {row['unit']} | {row['count']} | {row['note']} |")
    return lines


def write_csv(path: Path, rows: Sequence[Dict[str, Any]], columns: Optional[Sequence[str]] = None) -> None:
    if not rows:
        path.write_text("", encoding="utf-8")
        return
    if columns is None:
        cols: List[str] = []
        for row in rows:
            for key in row:
                if key not in cols and not str(key).startswith("_"):
                    cols.append(key)
    else:
        cols = list(columns)
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in cols})


def run_experiment(out_dir: Path, workdir: Path, profile: str, sections: Sequence[str]) -> Dict[str, Any]:
    product = product_default_rates()
    meta: Dict[str, Any] = {
        "tool": "backend/tools/intelligence_balance_experiment.py",
        "profile": profile, "sections": list(sections),
        "started_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "python": sys.version.split()[0], "platform": platform.platform(),
        "seeds_full": list(SEEDS_FULL), "seeds_coop": list(SEEDS_COOP), "seeds_longrun": list(SEEDS_LONGRUN),
        "product_default_rates": product,
        "promo_regimes": PROMO_REGIMES,
        "real_db_before": real_db_fingerprint(),
    }
    try:
        meta["git_head"] = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=10).stdout.strip() or "unknown"
        meta["git_dirty"] = bool(subprocess.run(["git", "-C", str(ROOT), "status", "--porcelain"], capture_output=True, text=True, timeout=10).stdout.strip())
    except Exception:
        meta["git_head"] = "unknown"
    data: Dict[str, Any] = {"meta": meta}
    t_all = time.perf_counter()
    if "rates" in sections:
        t0 = time.perf_counter()
        data["rates"] = build_rate_tables()
        data["meta"]["rates_seconds"] = round(time.perf_counter() - t0, 3)
        print(f"[rates] curves={len(data['rates']['curves'])} gold={len(data['rates']['gold'])} affordability={len(data['rates']['affordability'])}", flush=True)
    if "scenarios" in sections or "counter" in sections:
        t0 = time.perf_counter()
        configs = build_scenario_configs(profile)
        if "counter" not in sections:
            configs = [c for c in configs if c["family"] != "counter"]
        if "scenarios" not in sections:
            configs = [c for c in configs if c["family"] == "counter"]
        print(f"[scenarios] configs={len(configs)} seeds/profile={profile}", flush=True)
        rows: List[Dict[str, Any]] = []
        for i, cfg in enumerate(configs):
            row = run_scenario(cfg, workdir, product)
            rows.append(row)
            if row.get("error"):
                print(f"[scenarios] ERROR {cfg['label']} seed={cfg['seed']}: {row['error']}", flush=True)
            if (i + 1) % 20 == 0 or i + 1 == len(configs):
                print(f"[scenarios] {i + 1}/{len(configs)} elapsed={time.perf_counter() - t0:.1f}s errors={sum(1 for r in rows if r.get('error'))}", flush=True)
        data["scenarios"] = rows
        data["summary"] = summarize_scenarios(rows)
        data["meta"]["scenarios_seconds"] = round(time.perf_counter() - t0, 3)
        data["meta"]["scenario_configs"] = len(configs)
        data["meta"]["scenario_runs"] = len(rows)
        data["meta"]["scenario_errors"] = sum(1 for r in rows if r.get("error"))
    if "longrun" in sections:
        t0 = time.perf_counter()
        data["longrun"] = run_longrun_suite(workdir, product, profile)
        data["meta"]["longrun_seconds"] = round(time.perf_counter() - t0, 3)
        data["meta"]["longrun_rows"] = len(data["longrun"])
    if "perf" in sections:
        t0 = time.perf_counter()
        data["perf"] = run_perf_suite(workdir, product, profile)
        data["meta"]["perf_seconds"] = round(time.perf_counter() - t0, 3)
        data["meta"]["perf_rows"] = len(data["perf"])
    data["meta"]["total_seconds"] = round(time.perf_counter() - t_all, 2)
    data["meta"]["real_db_after"] = real_db_fingerprint()
    data["meta"]["real_db_unchanged"] = data["meta"]["real_db_before"] == data["meta"]["real_db_after"]
    data["meta"]["finished_at_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return data


def write_outputs(out_dir: Path, data: Dict[str, Any]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    rates = data.get("rates") or {}
    if rates:
        write_csv(out_dir / "rate_curves.csv", rates["curves"])
        write_csv(out_dir / "design24_gold_check.csv", rates["gold"])
        write_csv(out_dir / "value_thresholds.csv", rates["thresholds"])
        write_csv(out_dir / "affordability.csv", rates["affordability"])
    if data.get("scenarios"):
        write_csv(out_dir / "scenarios.csv", data["scenarios"], SCENARIO_COLUMNS)
        write_csv(out_dir / "scenario_summary.csv", data.get("summary") or [])
    if data.get("longrun"):
        write_csv(out_dir / "longrun.csv", data["longrun"], LONGRUN_COLUMNS)
    if data.get("perf"):
        write_csv(out_dir / "perf.csv", data["perf"])
    serial = {k: v for k, v in data.items()}
    (out_dir / "results.json").write_text(json.dumps(serial, ensure_ascii=False, indent=1, default=str), encoding="utf-8")


def write_report(out_dir: Path, data: Dict[str, Any]) -> str:
    from intelligence_balance_report import build_report_markdown, build_results_table_markdown  # local tests-support module

    out_dir.mkdir(parents=True, exist_ok=True)
    text = build_report_markdown(data)
    (out_dir / "REPORT.md").write_text(text, encoding="utf-8")
    (out_dir / "费率与样局结果表.md").write_text(build_results_table_markdown(data), encoding="utf-8")
    return text


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Design 24 intelligence balance lab (isolated, zero paid model)")
    parser.add_argument("--out", default="", help="output dir (CSV/JSON/Markdown); default: a fresh temp dir")
    parser.add_argument("--workdir", default="", help="scratch room root; default: fresh temp dir")
    parser.add_argument("--profile", choices=("tiny", "smoke", "full"), default="full")
    parser.add_argument("--sections", default="rates,scenarios,counter,longrun,perf", help="comma-separated: rates,scenarios,counter,longrun,perf")
    parser.add_argument("--from-json", default="", help="only regenerate REPORT.md from an existing results.json")
    parser.add_argument("--keep-workdir", action="store_true")
    args = parser.parse_args(argv)
    if args.from_json:
        data = json.loads(Path(args.from_json).read_text(encoding="utf-8"))
        out_dir = Path(args.out) if args.out else Path(args.from_json).resolve().parent
        write_report(out_dir, data)
        print(f"[report] wrote {out_dir / 'REPORT.md'}", flush=True)
        return 0
    out_dir = Path(args.out).resolve() if args.out else Path(tempfile.mkdtemp(prefix="ifrontier-balance-out-"))
    workdir = Path(args.workdir).resolve() if args.workdir else Path(tempfile.mkdtemp(prefix="ifrontier-balance-rooms-"))
    sections = [s.strip() for s in args.sections.split(",") if s.strip()]
    unknown = [s for s in sections if s not in {"rates", "scenarios", "counter", "longrun", "perf"}]
    if unknown:
        parser.error(f"unknown sections: {unknown}")
    workdir.mkdir(parents=True, exist_ok=True)
    print(f"[balance] profile={args.profile} sections={sections} out={out_dir} workdir={workdir}", flush=True)
    data = run_experiment(out_dir, workdir, args.profile, sections)
    write_outputs(out_dir, data)
    try:
        write_report(out_dir, data)
    except Exception as exc:
        print(f"[report] FAILED {type(exc).__name__}: {exc}", flush=True)
    real_before = data["meta"].get("real_db_before")
    real_after = data["meta"].get("real_db_after")
    print(f"[balance] done total={data['meta'].get('total_seconds')}s real_db_unchanged={real_before == real_after} out={out_dir}", flush=True)
    if not args.keep_workdir:
        shutil.rmtree(workdir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
