"""Design 24 balance lab: intelligence pricing, castes, participation, liquidity.

This tool is a reproducible, zero-paid-model, isolated study for task-17 (F组).
It only READS product code and calls production entry points; it never edits
product code or the real save.

What it measures
----------------
A. Pricing tables: cumulative/marginal fees for the *real* ``_pricing_for``
   policy (mutation ratios 1.08/1.10/1.12, inspection 1.06/1.08/1.10; old
   p=1/r=2 and linear controls), affordability against the real caste configs
   (WORKING 50k / MIDDLE 200k / ELITE 1M), the design-24 gold table and
   one-character/short-edit break-even thresholds.
B. Scenario matrix on a real isolated room (WorldEnv -> real SQLite + ledger +
   matching + MarketMaker + CommonBotEmergencyRunner + NewsMutationService):
   counterfactuals, edit sizes 1/16/71/80, castes, position sizes, liquidity,
   bot counts 3/7/13, structured-claim shapes, multi-editor cooperation and
   multi-source amplification, plus a real inspection/counter-evidence arm.
C. Fixed-strategy long run (4 rounds in one room, counterparty inventory
   depletion).
D. Lightweight performance smoke: broadcast fan-out, long version chain +
   deep patch inspection, concurrent mutations/inspections, multi-room
   isolation, restart persistence, long ledger reconciliation and many-bot
   news reactions.

Real injection points (see also REPORT.md)
------------------------------------------
* pricing: ``ifrontier.services.news_mutation_pricing._pricing_for(op).cumulative_cents``
* mutation: ``NewsMutationService.quote_mutation`` + ``commit_mutation``
* inspection: ``NewsMutationService.quote_inspection`` + ``commit_inspection``
* distribution: ``paid_promote_variant(..., reactor=legacy_reactor(runner))``
  and the production broadcast path ``broadcast_variant_once`` +
  ``record_legacy_broadcast`` + ``run_broadcast_reaction`` (mirrors
  ``POST /news/broadcast`` after its HTTP auth guard; the service is the
  version-author path so a fake child authored by the editor may be broadcast
  for free, subject to the real 40% collective attention roll in
  ``maybe_react``).
* bots: ``NewsService.deliver_variant`` + ``CommonBotEmergencyRunner``
  (``react_to_delivery`` for paid delivery, ``maybe_react`` for broadcast).
* market: ``MarketMaker.tick_once`` + ``submit_limit_order`` + real ledger.
* castes: ``ifrontier.domain.players.caste.get_caste_config``.
* HTTP/real-auth coverage for mutation/patch/onboarding lives in the Round-24
  suites owned by A/B/D/E; this lab records service-level injection points.

Rate regimes (recorded on every row)
------------------------------------
* ``new``: product defaults mutation 0.10/1.10, inspection 0.05/1.08; if the
  product default ever differs the tool injects these via env and records
  ``rate_source=env_injection`` instead of ``product_default``.
* ``*_r_*``: env-injected ratio controls (mutation 1.08/1.12, inspection
  1.06/1.10) with the same p.
* ``old``: env-injected historical p=1, r=2 (overflow/regression control).
* promotion: ``prod`` = production defaults 500.0 / 1.0 (primary);
  ``cheap`` = prior-scenario test override 1.0 / 0.5 (sensitivity only).

Isolation
---------
Every run gets a fresh temp room under ``--workdir`` (default: a fresh temp
dir) via the production ``WorldEnv`` test support; the real save
(``backend/data``, ``global_studio.db``) is fingerprinted before/after and
never written.  No network, no LLM (``_llm_decide_from_news`` is replaced by a
raising stub so any accidental call fails loudly).

Recompute
---------
    E:\\CondaEnvs\\ifrontier\\python.exe backend/tools/intelligence_balance_experiment.py ^
        --profile full --out 验收记录/情报费率与多人经济样局/experiments
    pytest backend/tests/test_intelligence_balance_experiments.py -q
Under the local sandbox wrapper: ``pytest-tmp-check\\run-pytest.cmd ...``.
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import json
import os
import random
import shutil
import statistics
import sys
import tempfile
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
for _p in (str(BACKEND / "src"), str(BACKEND / "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pytest  # noqa: E402  (MonkeyPatch + test support reuse)
from news_time_legacy import ensure_default_legacy_timing  # noqa: E402

# Design-24 balance experiments assert immediate bot/MM reactions and old
# promotion timing; default them to legacy unless a timed experiment pins timed.
ensure_default_legacy_timing()

# ---------------------------------------------------------------------------
# Story constants (all edits/claims are visible text only; no hidden truth)
# ---------------------------------------------------------------------------

SYMBOL = "AAA"
P0 = 10.0
ROOT_TEXT = "本行未暂停兑付，各网点照常营业。"
FAKE_1_TEXT = "本行暂停兑付，各网点照常营业。"
EXT = (
    "暂停兑付，挤兑风险上升，监管部门已介入调查，部分网点出现排队取款，"
    "相关账户可能被冻结，储户需尽快前往网点处理，本行暂未对此作出回应，"
    "后续进展将持续跟进报道，请广大储户保持关注并合理安排资金，"
    "避免集中取款造成不便，本行将依法配合相关部门开展核查工作并适时公布进展。"
)
COUNTER_TEXT = "独立巡检：本行兑付正常，各网点照常营业，未发现暂停兑付情况。"
CLAIM_UP_AUTO = {"impact_map": {SYMBOL: "UP"}}
CLAIM_UP_CUSTOM = {"impact_map": {SYMBOL: "UP"}, "claim_text": "本行兑付正常"}
CLAIM_DOWN_AUTO = {"impact_map": {SYMBOL: "DOWN"}}
CLAIM_DOWN_CUSTOM = {"impact_map": {SYMBOL: "DOWN"}, "claim_text": "本行兑付暂停"}

SEEDS_FULL = (20261218, 20261219, 20261220, 20261221, 20261222)
SEEDS_COOP = (20261218, 20261219, 20261220)
SEEDS_SMOKE = (20261218, 20261219)
SEEDS_LONGRUN = (20261218, 20261219, 20261220)

PROMO_REGIMES = {
    "prod": {"base": 500.0, "mult": 1.0},
    "cheap": {"base": 1.0, "mult": 0.5},
}
RATE_SPECS: List[Dict[str, Any]] = [
    {"label": "new_default", "mutation_p": "0.10", "mutation_r": "1.10", "inspection_p": "0.05", "inspection_r": "1.08"},
    {"label": "mutation_r_1.08", "mutation_p": "0.10", "mutation_r": "1.08", "inspection_p": "0.05", "inspection_r": "1.08"},
    {"label": "mutation_r_1.12", "mutation_p": "0.10", "mutation_r": "1.12", "inspection_p": "0.05", "inspection_r": "1.08"},
    {"label": "inspection_r_1.06", "mutation_p": "0.10", "mutation_r": "1.10", "inspection_p": "0.05", "inspection_r": "1.06"},
    {"label": "inspection_r_1.10", "mutation_p": "0.10", "mutation_r": "1.10", "inspection_p": "0.05", "inspection_r": "1.10"},
    {"label": "old_rates", "mutation_p": "1.0", "mutation_r": "2.0", "inspection_p": "1.0", "inspection_r": "2.0"},
    {"label": "linear_old", "mutation_p": "0.05", "mutation_r": "1.0", "inspection_p": "0.05", "inspection_r": "1.0"},
]
RATE_SPEC_BY_LABEL = {spec["label"]: spec for spec in RATE_SPECS}

DESIGN24_MUTATION_GOLD = {1: 0.10, 5: 0.61, 10: 1.59, 16: 3.59, 20: 5.73, 30: 16.45, 40: 44.26, 57: 227.76, 60: 303.48, 69: 716.95, 80: 2047.40, 100: 13779.61, 120: 92708.07}
DESIGN24_INSPECTION_GOLD = {1: 0.05, 5: 0.29, 10: 0.72, 16: 1.52, 20: 2.29, 30: 5.66, 40: 12.95, 57: 49.61, 60: 62.66, 69: 125.88, 80: 294.35, 100: 1374.23, 120: 6407.50}

_MUTATION_ENV = ("IF_NEWS_MUTATION_FIRST_CHAR_CASH", "IF_NEWS_MUTATION_GROWTH_RATIO", "IF_NEWS_MUTATE_CASH_PER_CHAR")
_INSPECTION_ENV = ("IF_NEWS_INSPECTION_FIRST_CHAR_CASH", "IF_NEWS_INSPECTION_GROWTH_RATIO")
_PROMO_ENV = ("IF_NEWS_PROPAGATE_CASH_PER_DELIVERY", "IF_NEWS_PROPAGATE_MUTATION_MULT")

SCENARIO_COLUMNS = [
    "run_id", "group_key", "row_key", "family", "label", "seed", "rate_spec", "rate_source", "mutation_p", "mutation_r",
    "inspection_p", "inspection_r", "pricing_version", "promo_regime", "promo_source", "promo_base", "promo_mult",
    "story", "caste", "cash0", "position", "do_edit", "do_trade", "edit_target", "edit_units_total", "text_units",
    "claim_units", "claim_waived_units", "n_editors", "handoff", "n_bots", "n_contrarians",
    "liquidity", "lp_bid_qty", "lp_ask_qty", "source_count", "fake_dist", "fake_attention",
    "fake_delivered", "counter_timing", "counter_dist", "inspect_mode", "inspect_units",
    "inspect_fee", "counter_attention", "counter_delivered", "counter_fee", "mut_quotes",
    "mutation_fee", "handoff_fee", "promo_fee", "attacker_fees", "defender_fees", "fees_total",
    "trader_fees", "extraction_gross", "trader_vs_hold", "trader_abs_pnl", "coalition_net",
    "last_price", "price_change_pct", "n_trades", "bot_sell_qty", "bot_buy_qty",
    "follower_actions", "contrarian_action", "counter_actions", "monoculture_share",
    "n_follower_judged", "elapsed_s", "error",
]


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


EPOCH = datetime(2026, 12, 17, 9, 0, 0, tzinfo=timezone.utc)


def at(seconds: int) -> datetime:
    return EPOCH + timedelta(seconds=int(seconds))


def _clear_env(keys: Iterable[str], mp: Any = None) -> None:
    for key in keys:
        if mp is not None:
            mp.delenv(key, raising=False)
        else:
            os.environ.pop(key, None)


def _set_env(values: Dict[str, Any], mp: Any = None) -> None:
    for key, value in values.items():
        if mp is not None:
            mp.setenv(key, str(value))
        else:
            os.environ[key] = str(value)


@contextlib.contextmanager
def _env_scope(values: Dict[str, Any], clear: Iterable[str] = ()):
    """Standalone env override (rate tables) with exact restore."""
    saved = {key: os.environ.get(key) for key in set(values) | set(clear)}
    try:
        for key in clear:
            os.environ.pop(key, None)
        for key, value in values.items():
            os.environ[key] = str(value)
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def product_default_rates() -> Dict[str, Any]:
    """Read the *current* code-default pricing with all pricing env cleared."""
    from ifrontier.services.news_mutation_pricing import INSPECTION_OP, MUTATION_OP, _pricing_for

    with _env_scope({}, clear=_MUTATION_ENV + _INSPECTION_ENV):
        mutation = _pricing_for(MUTATION_OP)
        inspection = _pricing_for(INSPECTION_OP)
    return {
        "mutation": mutation.public(),
        "inspection": inspection.public(),
        "source": "product_default",
    }


def _spec_env(spec: Dict[str, Any], product: Dict[str, Any]) -> Tuple[Dict[str, str], str]:
    """Env overrides needed so ``spec`` becomes effective; source label."""
    desired = {
        "mutation_p": float(spec["mutation_p"]),
        "mutation_r": float(spec["mutation_r"]),
        "inspection_p": float(spec["inspection_p"]),
        "inspection_r": float(spec["inspection_r"]),
    }
    defaults = {
        "mutation_p": float(product["mutation"]["first_char_cash"]),
        "mutation_r": float(product["mutation"]["growth_ratio"]),
        "inspection_p": float(product["inspection"]["first_char_cash"]),
        "inspection_r": float(product["inspection"]["growth_ratio"]),
    }
    if desired == defaults:
        return {}, "product_default"
    overrides = {
        "IF_NEWS_MUTATION_FIRST_CHAR_CASH": spec["mutation_p"],
        "IF_NEWS_MUTATION_GROWTH_RATIO": spec["mutation_r"],
        "IF_NEWS_INSPECTION_FIRST_CHAR_CASH": spec["inspection_p"],
        "IF_NEWS_INSPECTION_GROWTH_RATIO": spec["inspection_r"],
    }
    return overrides, "env_injection"


def effective_rates(spec: Dict[str, Any], product: Dict[str, Any], mp: Any = None) -> Dict[str, Any]:
    """Apply env for ``spec`` (through monkeypatch or os.environ) and read back."""
    from ifrontier.services.news_mutation_pricing import INSPECTION_OP, MUTATION_OP, _pricing_for

    overrides, source = _spec_env(spec, product)
    if mp is not None:
        _clear_env(_MUTATION_ENV + _INSPECTION_ENV, mp)
        _set_env(overrides, mp)
        mutation = _pricing_for(MUTATION_OP)
        inspection = _pricing_for(INSPECTION_OP)
    else:
        with _env_scope(overrides, clear=_MUTATION_ENV + _INSPECTION_ENV):
            mutation = _pricing_for(MUTATION_OP)
            inspection = _pricing_for(INSPECTION_OP)
    expected = {
        "mutation": (float(spec["mutation_p"]), float(spec["mutation_r"])),
        "inspection": (float(spec["inspection_p"]), float(spec["inspection_r"])),
    }
    got = {
        "mutation": (float(mutation.public()["first_char_cash"]), float(mutation.public()["growth_ratio"])),
        "inspection": (float(inspection.public()["first_char_cash"]), float(inspection.public()["growth_ratio"])),
    }
    if got != expected:
        raise RuntimeError(f"pricing config mismatch for {spec['label']}: expected {expected}, got {got}")
    return {
        "mutation": mutation.public(),
        "inspection": inspection.public(),
        "source": source,
        "env": overrides,
    }


def _promo_env(regime: str, mp: Any = None) -> Tuple[float, float, str]:
    spec = PROMO_REGIMES[regime]
    values = {
        "IF_NEWS_PROPAGATE_CASH_PER_DELIVERY": spec["base"],
        "IF_NEWS_PROPAGATE_MUTATION_MULT": spec["mult"],
    }
    if mp is not None:
        _set_env(values, mp)
    else:
        _set_env(values)
    source = "product_default" if regime == "prod" else "env_override"
    return float(spec["base"]), float(spec["mult"]), source


def _edit_text(target: int) -> str:
    if target == 1:
        return FAKE_1_TEXT
    if target <= 0 or target > len(EXT):
        raise ValueError(f"unsupported edit target {target} (EXT len {len(EXT)})")
    return ROOT_TEXT + EXT[:target]


def _claim_pair(story: str) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    if story == "text_only":
        return None, None
    if story == "claim_auto":
        return dict(CLAIM_UP_AUTO), dict(CLAIM_DOWN_AUTO)
    if story == "claim_custom":
        return dict(CLAIM_UP_CUSTOM), dict(CLAIM_DOWN_CUSTOM)
    if story == "claim_bodyonly":
        return dict(CLAIM_UP_AUTO), dict(CLAIM_UP_AUTO)
    raise ValueError(f"unknown story shape {story!r}")


def _median(values: Sequence[float]) -> float:
    vals = [float(v) for v in values if v is not None]
    return float(statistics.median(vals)) if vals else 0.0


def _mean(values: Sequence[float]) -> float:
    vals = [float(v) for v in values if v is not None]
    return float(statistics.fmean(vals)) if vals else 0.0


def _quantile(values: Sequence[float], q: float) -> float:
    vals = sorted(float(v) for v in values if v is not None)
    if not vals:
        return 0.0
    pos = (len(vals) - 1) * q
    lo = int(pos)
    hi = min(len(vals) - 1, lo + 1)
    frac = pos - lo
    return vals[lo] * (1 - frac) + vals[hi] * frac


def real_db_fingerprint() -> Dict[str, Any]:
    """Stat-only fingerprint of the real save locations (never opens them)."""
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
        rel = str(path.relative_to(ROOT)).replace("\\", "/")
        if path.is_file():
            st = path.stat()
            out[rel] = {"kind": "file", "size": int(st.st_size), "mtime_ns": int(st.st_mtime_ns)}
        elif path.is_dir():
            entries = []
            try:
                for child in sorted(path.iterdir()):
                    st = child.stat()
                    entries.append([child.name, int(st.st_size), int(st.st_mtime_ns)])
            except OSError:
                entries = []
            out[rel] = {"kind": "dir", "entries": entries}
    return out


# ---------------------------------------------------------------------------
# B. Scenario harness (real production services in an isolated room)
# ---------------------------------------------------------------------------


class _ForbiddenLLM(Exception):
    pass


def _no_llm(**kwargs: Any) -> Any:
    raise _ForbiddenLLM("LLM must not be called by balance-lab scenarios")


def _trade_events(room: str) -> List[Dict[str, Any]]:
    from market_reaction_support import query

    rows = query(
        room,
        "SELECT event_id, occurred_at, payload_json FROM events "
        "WHERE event_type IN ('trade.executed', 'EventType.TRADE_EXECUTED') ORDER BY rowid ASC",
    )
    out: List[Dict[str, Any]] = []
    for row in rows:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except Exception:
            continue
        if str(payload.get("symbol") or "").upper() == SYMBOL:
            out.append({"event_id": row["event_id"], **payload})
    return out


def _acct(room: str, account_id: str) -> Dict[str, float]:
    from ifrontier.infra.sqlite.ledger import get_snapshot
    from market_reaction_support import in_room

    with in_room(room):
        snap = get_snapshot(account_id)
    return {"cash": float(snap.cash), "pos": float((snap.positions or {}).get(SYMBOL, 0.0))}


def _last_price(room: str) -> float:
    from ifrontier.infra.sqlite.market import get_last_price
    from market_reaction_support import in_room

    with in_room(room):
        return float(get_last_price(SYMBOL) or P0)


def _promote(room: str, news: Any, store: Any, runner: Any, variant_id: str, actor: str, limit: int, when: datetime, key: str) -> Dict[str, Any]:
    from ifrontier.services.news_delivery_legacy import legacy_reactor, paid_promote_variant
    from market_reaction_support import in_room

    with in_room(room):
        return paid_promote_variant(
            news,
            variant_id=variant_id,
            from_actor_id=actor,
            limit=int(limit),
            spend_cash=10_000_000.0,
            visibility_level="NORMAL",
            request_key=key,
            correlation_id=None,
            now=when,
            reactor=legacy_reactor(runner),
            event_store=store,
        )


def _broadcast(room: str, news: Any, store: Any, runner: Any, variant_id: str, actor: str, limit: int, when: datetime) -> Dict[str, Any]:
    from ifrontier.infra.sqlite import news_delivery as nd_db
    from ifrontier.services import news_delivery_legacy as legacy
    from market_reaction_support import in_room

    with in_room(room):
        nd_db.ensure_schema()
        delivered, event, replayed = news.broadcast_variant_once(
            variant_id=variant_id,
            channel="PUBLIC",
            visibility_level="NORMAL",
            actor_id=actor,
            limit_users=int(limit),
            correlation_id=None,
            now=when,
        )
        plan_id = legacy.legacy_broadcast_plan_id(event.correlation_id)
        legacy.record_legacy_broadcast(
            plan_id=plan_id,
            variant_id=variant_id,
            event=event,
            delivered_count=int(delivered),
            requested_channel="PUBLIC",
            visibility_level="NORMAL",
            actor_id=actor,
            replayed=bool(replayed),
        )
        emitted = legacy.run_broadcast_reaction(
            plan_id=plan_id, event=event, reactor=legacy.legacy_reactor(runner), now=when, event_store=store
        )
    return {"delivered": int(delivered), "emitted": len(emitted), "event": event}


def _actions(room: str, bots: Sequence[str], variant_ids: Sequence[str]) -> Dict[str, List[str]]:
    from market_reaction_support import latest_trace

    out: Dict[str, List[str]] = {}
    for bot in bots:
        acts: List[str] = []
        for vid in variant_ids:
            trace = latest_trace(room, account_id=bot, variant_id=vid)
            if not trace:
                continue
            decisions = (trace.get("judgment") or {}).get("decisions") or []
            acts.append(str(decisions[0].get("action")) if decisions else "?")
        out[bot] = acts
    return out


def _first_actions(actions: Dict[str, List[str]]) -> Tuple[Dict[str, int], List[str]]:
    firsts: List[str] = []
    for acts in actions.values():
        clean = [a for a in acts if a and a != "?"]
        firsts.append(clean[0] if clean else "NONE")
    counts = {key: firsts.count(key) for key in ("SELL", "BUY", "HOLD", "NONE")}
    return counts, firsts


def _action_text(counts: Dict[str, int]) -> str:
    return f"SELL={counts['SELL']},BUY={counts['BUY']},HOLD={counts['HOLD']},NONE={counts['NONE']}"


def run_scenario(cfg: Dict[str, Any], workdir: Path, product: Dict[str, Any]) -> Dict[str, Any]:
    """Run one isolated real-market scenario and return one row."""
    from market_reaction_support import (
        card, cohort, count, in_room, latest_trace, make_account, make_runner, package,
        prepare_room, query, setup_market, t,
    )
    from ifrontier.infra.sqlite import news as news_db
    from ifrontier.infra.sqlite.ledger import create_account
    from ifrontier.services.market_maker import MarketMaker, MarketMakerConfig
    from ifrontier.services.matching import submit_limit_order
    from ifrontier.services.news_mutation import NewsMutationService
    from ifrontier.services.news_patch import visible_units
    from world_template_support import WorldEnv

    started = time.time()
    run_id = uuid.uuid4().hex[:10]
    seed = int(cfg["seed"])
    group_key = f"{cfg['family']}:{cfg['label']}:{cfg.get('fake_dist') or 'none'}:{cfg['promo_regime']}"
    spec = RATE_SPEC_BY_LABEL[cfg["rate_spec"]]
    story = cfg["story"]
    edit_target = int(cfg["edit_target"])
    do_edit = bool(cfg["do_edit"])
    do_trade = bool(cfg["do_trade"])
    fake_dist = cfg["fake_dist"]
    counter_timing = cfg.get("counter_timing", "off")
    inspect_mode = cfg.get("inspect_mode", "none")
    counter_dist = cfg.get("counter_dist", "broadcast")
    n_bots = int(cfg["n_bots"])
    n_editors = int(cfg["editors"])
    source_count = int(cfg["source_count"])
    position = float(cfg["position"])
    cash0 = float(cfg["cash0"])
    lp_bid, lp_ask = {"low": (60.0, 60.0), "high": (300.0, 300.0), "deep": (1000.0, 1000.0)}[cfg["liquidity"]]

    mp = pytest.MonkeyPatch()
    run_dir = workdir / f"run-{run_id}"
    env: Optional[WorldEnv] = None
    row: Dict[str, Any] = {
        "run_id": run_id, "group_key": group_key, "row_key": f"{group_key}:seed{seed}",
        "family": cfg["family"], "label": cfg["label"], "seed": seed,
        "rate_spec": cfg["rate_spec"], "promo_regime": cfg["promo_regime"],
        "story": story, "caste": cfg["caste"], "cash0": cash0, "position": position,
        "do_edit": do_edit, "do_trade": do_trade,
        "edit_target": edit_target if do_edit else 0, "n_editors": n_editors,
        "handoff": cfg.get("handoff", "paid"), "n_bots": n_bots,
        "n_contrarians": 1, "liquidity": cfg["liquidity"], "lp_bid_qty": lp_bid,
        "lp_ask_qty": lp_ask, "source_count": source_count if do_edit else 0,
        "fake_dist": fake_dist if do_edit else "none",
        "counter_timing": counter_timing, "counter_dist": counter_dist,
        "inspect_mode": inspect_mode,
    }
    try:
        eff = effective_rates(spec, product, mp=mp)
        promo_base, promo_mult, promo_source = _promo_env(cfg["promo_regime"], mp=mp)
        row.update({
            "rate_source": eff["source"],
            "mutation_p": eff["mutation"]["first_char_cash"],
            "mutation_r": eff["mutation"]["growth_ratio"],
            "inspection_p": eff["inspection"]["first_char_cash"],
            "inspection_r": eff["inspection"]["growth_ratio"],
            "pricing_version": eff["mutation"]["version"],
            "promo_source": promo_source, "promo_base": promo_base, "promo_mult": promo_mult,
        })
        env = WorldEnv(run_dir, mp)
        mp.setattr("ifrontier.services.commonbot._llm_decide_from_news", _no_llm)
        rng = random.Random(seed)
        random.seed(seed)

        card_defs = [
            card(f"bank-rumor-{i}", kind="RUMOR", text=ROOT_TEXT, symbols=(SYMBOL,), schedule_offset=100000, tags=["bank"])
            for i in range(source_count if do_edit else 1)
        ]
        card_defs.append(card("counter-card", kind="RUMOR", text=COUNTER_TEXT, symbols=(SYMBOL,), schedule_offset=100000, tags=["counter"]))
        room, card_map = prepare_room(env, package(card_defs), label=f"bal-{run_id}")
        setup_market(room, [(SYMBOL, "FINANCE", P0)])

        # -- accounts --------------------------------------------------------
        make_account(room, "user:editor1", cash=cash0, positions={SYMBOL: position}, news_user=True)
        editor_ids = ["user:editor1"] + [f"user:editor{i}" for i in range(2, n_editors + 1)]
        for editor in editor_ids[1:]:
            make_account(room, editor, cash=50_000.0, news_user=True)
        make_account(room, "user:bank", cash=0.0, news_user=True)
        inspector_ids = [f"user:inspector{i}" for i in range(1, 5)]
        for inspector in inspector_ids:
            make_account(room, inspector, cash=50_000.0, news_user=True)
        make_account(room, "user:lp", cash=5_000_000.0, positions={SYMBOL: 5000.0}, news_user=True)
        make_account(room, "mm:test", cash=1_000_000.0, positions={SYMBOL: 300.0}, owner_type="market_maker")

        bot_defs: List[Tuple[str, float, float, str, str, float, float, str]] = []
        bot_defs.append(("bot:bal:inst", 100_000.0, 300.0, "institution", "follow", 0.70, 1.15, "inst"))
        for i in range(1, n_bots):
            bot_defs.append((f"bot:bal:ret{i}", 40_000.0, 100.0, "retail", "follow", 1.10, 0.90, "ret"))
        bot_defs.append(("bot:bal:contra", 80_000.0, 100.0, "retail", "contrarian", 0.90, 0.70, "contra"))
        follower_ids = [b[0] for b in bot_defs if b[7] != "contra"]
        contrarian_id = "bot:bal:contra"
        all_bot_ids = follower_ids + [contrarian_id]
        cohorts = []
        for bid, bcash, bqty, persona, mode, sens, risk, _kind in bot_defs:
            make_account(room, bid, cash=bcash, positions={SYMBOL: bqty}, owner_type="bot", news_user=True)
            cohorts.append(cohort(bid.replace("bot:bal:", "c_"), bid, persona=persona, judgment_mode=mode, rumor_sensitivity=sens, risk_appetite=risk))
        store, news, runner = make_runner(cohorts)
        final_editor = editor_ids[-1]

        # -- deterministic follow graph --------------------------------------
        with in_room(room):
            for i in range(n_editors - 1):
                news.follow(follower_id=editor_ids[i + 1], followee_id=editor_ids[i])
            for bot in follower_ids:
                news.follow(follower_id=bot, followee_id=final_editor)
                if counter_dist == "paid":
                    news.follow(follower_id=bot, followee_id="user:inspector1")

        # -- baseline market maker + resting liquidity -----------------------
        mm = MarketMaker(cfg=MarketMakerConfig(account_id="mm:test", spread_pct=0.02, min_qty=1.0))
        mp.setenv("IF_GAME_NOW_UTC", _iso(at(110)))
        with in_room(room):
            mm.tick_once(now=at(110), record_trace=True)
        mp.setenv("IF_GAME_NOW_UTC", _iso(at(115)))
        with in_room(room):
            submit_limit_order(account_id="user:lp", symbol=SYMBOL, side="BUY", price=9.90, quantity=lp_bid)
            submit_limit_order(account_id="user:lp", symbol=SYMBOL, side="SELL", price=10.10, quantity=lp_ask)

        # -- root delivery ---------------------------------------------------
        root_claim, child_claim = _claim_pair(story)
        root_ids: Dict[int, str] = {}
        mp.setenv("IF_GAME_NOW_UTC", _iso(at(120)))
        with in_room(room):
            for i in range(source_count if do_edit else 1):
                rid, _ = news.emit_variant(card_id=card_map[f"bank-rumor-{i}"], author_id="user:bank", text=ROOT_TEXT, visible_claim=root_claim, now=at(120))
                root_ids[i] = str(rid)
                news.deliver_variant(variant_id=str(rid), to_player_id=editor_ids[0], from_actor_id="user:bank", visibility_level="NORMAL", delivery_reason="INTELLIGENCE:root", now=at(121))

        fees_by_actor: Dict[str, float] = defaultdict(float)
        mut_quotes: List[Dict[str, Any]] = []
        handoff_fees = 0.0
        promo_fee = 0.0
        inspect_fee = 0.0
        counter_fee = 0.0
        inspect_units = 0
        mutation_fee = 0.0
        handoff_fees_by_actor: Dict[str, float] = defaultdict(float)
        fake_attention = "na"
        fake_delivered = 0
        counter_attention = "na"
        counter_delivered = 0

        def do_mutation(editor: str, parent_id: str, text: str, claim: Any, when: datetime, tag: str) -> str:
            nonlocal mutation_fee
            svc = NewsMutationService(news)
            with in_room(room):
                q = svc.quote_mutation(parent_variant_id=parent_id, editor_id=editor, new_text=text, visible_claim=claim, now=when)
                out = svc.commit_mutation(editor_id=editor, new_text=text, parent_variant_id=parent_id, quote_id=q["quote_id"], visible_claim=claim, max_spend_cash=10_000_000.0, now=when)
            mut_quotes.append({
                "tag": tag, "editor": editor, "units": int(q["edit_units"]),
                "text_units": int(q["text_edit_units"]), "claim_raw_units": int(q.get("claim_edit_units") or 0),
                "claim_waived": int(q.get("claim_waived_units") or 0),
                "claim_charged": int(q.get("claim_charged_units") or 0),
                "units_before": int(q["units_before"]), "units_after": int(q["units_after"]),
                "cost_cash": float(q["cost_cash"]), "pricing_version": q["pricing"]["version"],
            })
            fee = float(out.cost_cash)
            mutation_fee += fee
            fees_by_actor[editor] += fee
            return str(out.new_variant_id)

        # -- front-run sell ---------------------------------------------------
        front_qty = min(position, lp_bid + 20.0) if (do_trade and position > 0) else 0.0
        mp.setenv("IF_GAME_NOW_UTC", _iso(at(150)))
        if front_qty > 0:
            with in_room(room):
                submit_limit_order(account_id="user:editor1", symbol=SYMBOL, side="SELL", price=9.90, quantity=front_qty)

        # -- pre-bunk counter (optional, before the fake is distributed) ------
        counter_variant: Optional[str] = None
        counter_event: Optional[Dict[str, Any]] = None
        if counter_timing == "before":
            random.seed(seed)
            mp.setenv("IF_GAME_NOW_UTC", _iso(at(153)))
            with in_room(room):
                cv, _ = news.emit_variant(card_id=card_map["counter-card"], author_id="user:inspector1", text=COUNTER_TEXT, visible_claim=CLAIM_UP_AUTO, now=at(153))
            counter_variant = str(cv)
            if counter_dist == "broadcast":
                with in_room(room):
                    counter_event = _broadcast(room, news, store, runner, counter_variant, "user:inspector1", 500, at(154))
            else:
                with in_room(room):
                    counter_event = _promote(room, news, store, runner, counter_variant, "user:inspector1", n_bots, at(154), f"{run_id}:counter")
            counter_delivered = int(counter_event.get("delivered") or counter_event.get("delivered_count") or 0)
            counter_fee = float(counter_event.get("charge_cash") or 0.0)
            if counter_fee:
                fees_by_actor["user:inspector1"] += counter_fee

        # -- edit(s) ----------------------------------------------------------
        fake_ids: List[str] = []
        edit_start = 160
        if do_edit:
            if n_editors == 1 and source_count == 1:
                target_text = _edit_text(edit_target)
                fake_ids.append(do_mutation(editor_ids[0], root_ids[0], target_text, child_claim, at(edit_start), "edit0"))
            elif source_count > 1:
                # independent source cards, each edited once (rich-player amplification)
                for si in range(source_count):
                    fake_ids.append(do_mutation(editor_ids[0], root_ids[si], _edit_text(edit_target), child_claim, at(edit_start + si), f"src{si}"))
            else:
                # sequential multi-editor chain: cumulative target = edit_target
                steps = []
                per = edit_target // n_editors
                acc = 0
                for i in range(n_editors):
                    acc += per if i < n_editors - 1 else edit_target - per * (n_editors - 1)
                    steps.append(acc)
                parent = root_ids[0]
                for i, editor in enumerate(editor_ids):
                    child_text = _edit_text(steps[i])
                    child_id = do_mutation(editor, parent, child_text, child_claim, at(edit_start + 2 * i), f"edit{i}")
                    if i == n_editors - 1:
                        fake_ids.append(child_id)
                    else:
                        hw = at(edit_start + 2 * i + 1)
                        if cfg.get("handoff", "paid") == "paid":
                            mp.setenv("IF_GAME_NOW_UTC", _iso(hw))
                            hres = _promote(room, news, store, runner, child_id, editor, 1, hw, f"{run_id}:handoff:{i}")
                            hfee = float(hres.get("charge_cash") or 0.0)
                            handoff_fees += hfee
                            handoff_fees_by_actor[editor] += hfee
                            fees_by_actor[editor] += hfee
                        else:
                            with in_room(room):
                                news.deliver_variant(variant_id=child_id, to_player_id=editor_ids[i + 1], from_actor_id=editor, visibility_level="NORMAL", delivery_reason="INTELLIGENCE:handoff", now=hw)
                        parent = child_id

        # -- distribute the fake ---------------------------------------------
        t_after_edits = edit_start + 2 * n_editors
        t_dist = max(170, t_after_edits) if counter_timing != "before" else 170
        if do_edit and fake_dist != "none" and fake_ids:
            if counter_timing != "before":
                random.seed(seed)  # the broadcast attention roll / paid sizes are the first draws
            for si, fake_id in enumerate(fake_ids):
                when = at(t_dist + 2 * si)
                mp.setenv("IF_GAME_NOW_UTC", _iso(when))
                if fake_dist == "broadcast":
                    res = _broadcast(room, news, store, runner, fake_id, final_editor, 500, when)
                    fake_delivered += int(res["delivered"])
                    fake_attention = "pass" if res["emitted"] else "fail"
                else:
                    res = _promote(room, news, store, runner, fake_id, final_editor, n_bots, when, f"{run_id}:promo:{si}")
                    fake_delivered += int(res.get("delivered") or 0)
                    fee = float(res.get("charge_cash") or 0.0)
                    promo_fee += fee
                    fees_by_actor[final_editor] += fee
                    fake_attention = "na"
            if fake_dist == "broadcast" and len(fake_ids) > 1:
                # record how many of the independent broadcasts passed attention
                pass

        # -- inspection + counter after fake ----------------------------------
        inspect_details: List[Dict[str, Any]] = []
        if counter_timing == "after" and fake_ids:
            fake_id = fake_ids[0]
            fake_text = _edit_text(edit_target)
            n_units = len(visible_units(fake_text))
            root_units = len(visible_units(ROOT_TEXT))
            mp.setenv("IF_GAME_NOW_UTC", _iso(at(174)))
            windows: List[Tuple[str, int, int]] = []
            if inspect_mode == "single_window":
                if edit_target == 1:
                    windows = [(inspector_ids[0], 0, min(16, n_units))]
                else:
                    windows = [(inspector_ids[0], root_units, edit_target)]
            elif inspect_mode == "multi4":
                span = n_units if edit_target == 1 else edit_target
                base_start = 0 if edit_target == 1 else root_units
                per = span // 4
                for i in range(4):
                    start = base_start + per * i
                    length = per if i < 3 else span - per * 3
                    windows.append((inspector_ids[i], start, length))
            elif inspect_mode == "single_full":
                windows = [(inspector_ids[0], 0, min(32, n_units))]
            svc = NewsMutationService(news)
            for inspector, start, length in windows:
                with in_room(room):
                    iq = svc.quote_inspection(variant_id=fake_id, player_id=inspector, layer=1, window_start=start, window_length=length, now=at(174))
                    iout = svc.commit_inspection(variant_id=fake_id, player_id=inspector, layer=1, window_start=start, window_length=length, quote_id=iq["quote_id"], max_spend_cash=10_000_000.0, now=at(174))
                ifee = float(iout.cost_cash)
                inspect_fee += ifee
                inspect_units += int(iq["edit_units"])
                fees_by_actor[inspector] += ifee
                inspect_details.append({"inspector": inspector, "window": [start, length], "units": int(iq["edit_units"]), "fee": ifee, "changed": bool(iout.changed), "differences": len(iout.differences), "free": bool(iout.free)})
            random.seed(seed + 7)
            mp.setenv("IF_GAME_NOW_UTC", _iso(at(179)))
            with in_room(room):
                cv, _ = news.emit_variant(card_id=card_map["counter-card"], author_id="user:inspector1", text=COUNTER_TEXT, visible_claim=CLAIM_UP_AUTO, now=at(179))
            counter_variant = str(cv)
            mp.setenv("IF_GAME_NOW_UTC", _iso(at(180)))
            if counter_dist == "broadcast":
                with in_room(room):
                    counter_event = _broadcast(room, news, store, runner, counter_variant, "user:inspector1", 500, at(180))
            else:
                with in_room(room):
                    counter_event = _promote(room, news, store, runner, counter_variant, "user:inspector1", n_bots, at(180), f"{run_id}:counter")
            counter_delivered = int(counter_event.get("delivered") or counter_event.get("delivered_count") or 0)
            counter_fee = float(counter_event.get("charge_cash") or 0.0)
            if counter_fee:
                fees_by_actor["user:inspector1"] += counter_fee

        # -- buy back + snapshot ----------------------------------------------
        t_buy = 190 if (counter_timing == "after" or n_editors > 1) else (180 if counter_timing == "before" else 185)
        mp.setenv("IF_GAME_NOW_UTC", _iso(at(t_buy)))
        if front_qty > 0:
            with in_room(room):
                submit_limit_order(account_id="user:editor1", symbol=SYMBOL, side="BUY", price=9.90, quantity=front_qty)
        mp.setenv("IF_GAME_NOW_UTC", _iso(at(t_buy + 5)))
        last_price = _last_price(room)

        # -- outcome accounting -------------------------------------------------
        events = _trade_events(room)
        bot_set = set(all_bot_ids)
        sell_proceeds = sum(float(e.get("quantity") or 0.0) * float(e.get("price") or 0.0) for e in events if str(e.get("sell_account_id")) == "user:editor1")
        buy_cost = sum(float(e.get("quantity") or 0.0) * float(e.get("price") or 0.0) for e in events if str(e.get("buy_account_id")) == "user:editor1")
        extraction = sell_proceeds - buy_cost
        bot_sell_qty = sum(float(e.get("quantity") or 0.0) for e in events if str(e.get("sell_account_id")) in bot_set)
        bot_buy_qty = sum(float(e.get("quantity") or 0.0) for e in events if str(e.get("buy_account_id")) in bot_set)

        editor_init = {editor: {"cash": cash0 if editor == "user:editor1" else 50_000.0, "pos": position if editor == "user:editor1" else 0.0} for editor in editor_ids}
        editor_final = {editor: _acct(room, editor) for editor in editor_ids}
        trader_init = editor_init["user:editor1"]
        trader_final = editor_final["user:editor1"]
        trader_vs_hold = (trader_final["cash"] + trader_final["pos"] * last_price) - (trader_init["cash"] + trader_init["pos"] * last_price)
        trader_abs = (trader_final["cash"] + trader_final["pos"] * last_price) - (trader_init["cash"] + trader_init["pos"] * P0)
        coalition_net = sum(
            (editor_final[e]["cash"] + editor_final[e]["pos"] * last_price) - (editor_init[e]["cash"] + editor_init[e]["pos"] * last_price)
            for e in editor_ids
        )
        attacker_fees = mutation_fee + handoff_fees + promo_fee
        defender_fees = inspect_fee + counter_fee
        fees_total = attacker_fees + defender_fees
        trader_fees = float(fees_by_actor.get("user:editor1", 0.0))

        follower_actions = _actions(room, follower_ids, fake_ids) if fake_ids else {}
        contra_actions = _actions(room, [contrarian_id], fake_ids) if fake_ids else {}
        fcounts, _ = _first_actions(follower_actions)
        ccounts, _ = _first_actions(contra_actions)
        counter_actions: Dict[str, int] = {"SELL": 0, "BUY": 0, "HOLD": 0, "NONE": 0}
        if counter_variant:
            counter_actions, _ = _first_actions(_actions(room, follower_ids, [counter_variant]))
        judged = fcounts["SELL"] + fcounts["BUY"] + fcounts["HOLD"]
        monoculture = (max(fcounts["SELL"], fcounts["BUY"], fcounts["HOLD"]) / judged) if judged else 0.0
        if counter_variant and counter_attention == "na":
            counter_traces = _actions(room, follower_ids + [contrarian_id], [counter_variant])
            counter_attention = "pass" if any(any(a not in ("", "?") for a in acts) for acts in counter_traces.values()) else "fail"
        if fake_dist == "broadcast" and fake_ids:
            fake_attention = "pass" if judged else "fail"

        first_quote = mut_quotes[0] if mut_quotes else {}
        row.update({
            "edit_units_total": sum(int(q["units"]) for q in mut_quotes),
            "text_units": sum(int(q["text_units"]) for q in mut_quotes),
            "claim_units": sum(int(q["claim_raw_units"]) for q in mut_quotes),
            "claim_waived_units": sum(int(q["claim_waived"]) for q in mut_quotes),
            "mut_quotes": len(mut_quotes),
            "mutation_fee": round(mutation_fee, 2), "handoff_fee": round(handoff_fees, 2),
            "promo_fee": round(promo_fee, 2), "inspect_units": inspect_units,
            "inspect_fee": round(inspect_fee, 2), "counter_fee": round(counter_fee, 2),
            "attacker_fees": round(attacker_fees, 2), "defender_fees": round(defender_fees, 2),
            "fees_total": round(fees_total, 2), "trader_fees": round(trader_fees, 2),
            "extraction_gross": round(extraction, 2), "trader_vs_hold": round(trader_vs_hold, 2),
            "trader_abs_pnl": round(trader_abs, 2), "coalition_net": round(coalition_net, 2),
            "last_price": round(last_price, 4), "price_change_pct": round((last_price - P0) / P0 * 100.0, 3),
            "n_trades": len(events), "bot_sell_qty": round(bot_sell_qty, 2), "bot_buy_qty": round(bot_buy_qty, 2),
            "follower_actions": _action_text(fcounts), "contrarian_action": _action_text(ccounts),
            "counter_actions": _action_text(counter_actions), "monoculture_share": round(monoculture, 3),
            "n_follower_judged": judged,
            "fake_attention": fake_attention, "fake_delivered": fake_delivered,
            "counter_attention": counter_attention, "counter_delivered": counter_delivered,
            "pricing_version": first_quote.get("pricing_version", row.get("pricing_version", "")),
            "elapsed_s": round(time.time() - started, 3),
        })
        row["_inspect_details"] = inspect_details
        return row
    except Exception as exc:  # keep the matrix running; smoke/tests assert no errors
        row["error"] = f"{type(exc).__name__}: {exc}"
        row["elapsed_s"] = round(time.time() - started, 3)
        return row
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
        try:
            shutil.rmtree(run_dir, ignore_errors=True)
        except Exception:
            pass


def _cfg(family: str, label: str, **kw: Any) -> Dict[str, Any]:
    base = {
        "family": family, "label": label, "seed": SEEDS_FULL[0],
        "rate_spec": "new_default", "promo_regime": "prod", "story": "text_only",
        "caste": "MIDDLE", "cash0": 200_000.0, "position": 300.0,
        "edit_target": 1, "do_edit": True, "do_trade": True, "fake_dist": "paid",
        "n_bots": 3, "editors": 1, "handoff": "paid", "source_count": 1,
        "liquidity": "high", "counter_timing": "off", "inspect_mode": "none",
        "counter_dist": "broadcast",
    }
    base.update(kw)
    return base


SMOKE_GROUP_KEYS = {
    "counterfactual:none:none:prod", "counterfactual:trade_only:none:prod",
    "counterfactual:edit_only:broadcast:prod", "counterfactual:full:broadcast:prod",
    "counterfactual:full:paid:prod", "counterfactual:full:paid:cheap",
    "edit_size:edit16:broadcast:prod", "edit_size:edit80:broadcast:prod",
    "edit_size:edit80:paid:prod", "edit_size:edit1:paid:cheap",
    "caste:WORKING|edit1:broadcast:prod", "caste:ELITE|edit80:broadcast:prod", "caste:MIDDLE|edit1:paid:prod",
    "position:pos0:broadcast:prod", "position:pos1000:broadcast:prod",
    "liquidity:liq_low:broadcast:prod", "liquidity:liq_deep:broadcast:prod",
    "participants:bots13:broadcast:prod", "participants:bots13:paid:prod", "participants:bots7:broadcast:prod",
    "claim:claim_auto:broadcast:prod", "claim:claim_bodyonly:broadcast:prod", "claim:claim_custom:broadcast:prod",
    "coop:single80:broadcast:prod", "coop:coop4:broadcast:prod", "coop:coop4:paid:cheap", "coop:coop13:broadcast:cheap",
    "multisource:sources3:broadcast:prod", "multisource:sources3:paid:prod",
    "counter:fake_only:broadcast:prod", "counter:after_single_window_bcast:broadcast:prod",
    "counter:after_multi4_bcast:broadcast:prod", "counter:after_single_window_paid_prod:broadcast:prod",
    "counter:before_bcast:broadcast:prod",
}

TINY_GROUP_KEYS = {
    "counterfactual:none:none:prod", "counterfactual:trade_only:none:prod",
    "counterfactual:edit_only:broadcast:prod", "counterfactual:full:broadcast:prod",
    "counterfactual:full:paid:prod", "counterfactual:full:paid:cheap",
    "edit_size:edit16:broadcast:prod", "edit_size:edit80:paid:prod",
    "caste:WORKING|edit1:broadcast:prod", "caste:ELITE|edit80:broadcast:prod",
    "position:pos1000:broadcast:prod", "participants:bots7:broadcast:prod",
    "claim:claim_bodyonly:broadcast:prod", "multisource:sources3:broadcast:prod",
    "coop:single80:broadcast:prod", "coop:coop4:broadcast:cheap",
    "counter:fake_only:broadcast:prod", "counter:after_single_window_bcast:broadcast:prod",
    "counter:after_multi4_bcast:broadcast:prod", "counter:before_bcast:broadcast:prod",
}


def build_scenario_configs(profile: str = "full") -> List[Dict[str, Any]]:
    """Compact, explainable matrix (not a full Cartesian product)."""
    seeds = SEEDS_SMOKE if profile == "smoke" else ((20261218,) if profile == "tiny" else SEEDS_FULL)
    coop_seeds = SEEDS_SMOKE if profile == "smoke" else ((20261218,) if profile == "tiny" else SEEDS_COOP)
    configs: List[Dict[str, Any]] = []

    def add(cfg: Dict[str, Any], seed_list: Sequence[int] = seeds) -> None:
        for seed in seed_list:
            item = dict(cfg)
            item["seed"] = int(seed)
            configs.append(item)

    # 1) counterfactuals: none / trade-only / edit-only / full
    add(_cfg("counterfactual", "none", do_edit=False, do_trade=False, fake_dist="none"))
    add(_cfg("counterfactual", "trade_only", do_edit=False, do_trade=True, fake_dist="none"))
    for dist, regime in (("broadcast", "prod"), ("paid", "prod"), ("paid", "cheap")):
        add(_cfg("counterfactual", "edit_only", do_edit=True, do_trade=False, fake_dist=dist, promo_regime=regime))
        add(_cfg("counterfactual", "full", do_edit=True, do_trade=True, fake_dist=dist, promo_regime=regime))
    # 2) edit-size sweep: 1 / 16 / 71 / 80 units
    for target in (1, 16, 71, 80):
        add(_cfg("edit_size", f"edit{target}", edit_target=target, fake_dist="broadcast", promo_regime="prod"))
        add(_cfg("edit_size", f"edit{target}", edit_target=target, fake_dist="paid", promo_regime="prod"))
        add(_cfg("edit_size", f"edit{target}", edit_target=target, fake_dist="paid", promo_regime="cheap"))
    # 3) caste / wealth sweep
    from ifrontier.domain.players.caste import get_caste_config, list_caste_ids

    for caste in list_caste_ids():
        cash = float(get_caste_config(caste).initial_cash)
        for target in (1, 80):
            add(_cfg("caste", f"{caste}|edit{target}", caste=caste, cash0=cash, edit_target=target, fake_dist="broadcast", promo_regime="prod"))
            add(_cfg("caste", f"{caste}|edit{target}", caste=caste, cash0=cash, edit_target=target, fake_dist="paid", promo_regime="prod"))
            if target == 1:
                add(_cfg("caste", f"{caste}|edit{target}", caste=caste, cash0=cash, edit_target=target, fake_dist="paid", promo_regime="cheap"))
    # 4) position size sweep
    for pos in (0, 100, 300, 1000):
        for dist, regime in (("broadcast", "prod"), ("paid", "cheap")):
            add(_cfg("position", f"pos{int(pos)}", position=float(pos), edit_target=1, fake_dist=dist, promo_regime=regime))
    add(_cfg("position", "pos1000", position=1000.0, edit_target=1, fake_dist="paid", promo_regime="prod"))
    # 5) liquidity sweep (LP depth 60 / 300 / 1000)
    for liq in ("low", "high", "deep"):
        for dist, regime in (("broadcast", "prod"), ("paid", "cheap")):
            add(_cfg("liquidity", f"liq_{liq}", liquidity=liq, position=300.0, edit_target=1, fake_dist=dist, promo_regime=regime))
    for dist, regime in (("broadcast", "prod"), ("paid", "cheap")):
        add(_cfg("liquidity", "liq_deep|pos1000", liquidity="deep", position=1000.0, edit_target=1, fake_dist=dist, promo_regime=regime))
    # 6) participants (follower bots 3 / 7 / 13) + contrarian always present
    for nb in (3, 7, 13):
        add(_cfg("participants", f"bots{nb}", n_bots=nb, edit_target=1, fake_dist="broadcast", promo_regime="prod"))
        add(_cfg("participants", f"bots{nb}", n_bots=nb, edit_target=1, fake_dist="paid", promo_regime="prod"))
        add(_cfg("participants", f"bots{nb}", n_bots=nb, edit_target=1, fake_dist="paid", promo_regime="cheap"))
    # 7) structured-claim shapes at 1-char edit
    for story in ("text_only", "claim_auto", "claim_bodyonly", "claim_custom"):
        for dist, regime in (("broadcast", "prod"), ("paid", "cheap")):
            add(_cfg("claim", story, story=story, edit_target=1, fake_dist=dist, promo_regime=regime))
    # 8) multi-editor cooperation vs single
    coop_arms = [
        ("single80", dict(editors=1, edit_target=80)),
        ("coop4", dict(editors=4, edit_target=80, handoff="paid")),
        ("coop4_freehandoff", dict(editors=4, edit_target=80, handoff="free")),
        ("coop13", dict(editors=13, edit_target=80, handoff="paid")),
        ("coop13_freehandoff", dict(editors=13, edit_target=80, handoff="free")),
    ]
    for name, kw in coop_arms:
        if name == "single80":
            add(_cfg("coop", name, fake_dist="broadcast", promo_regime="prod", **kw), coop_seeds)
        else:
            add(_cfg("coop", name, fake_dist="broadcast", promo_regime="prod", **kw), coop_seeds)
            add(_cfg("coop", name, fake_dist="broadcast", promo_regime="cheap", **kw), coop_seeds)
    for name, kw in coop_arms:
        if name == "coop13":
            add(_cfg("coop", name, fake_dist="paid", promo_regime="cheap", **kw), coop_seeds)
        elif name == "coop13_freehandoff":
            continue
        else:
            for regime in ("prod", "cheap"):
                add(_cfg("coop", name, fake_dist="paid", promo_regime=regime, **kw), coop_seeds)
    # 9) multi-source amplification (three independent cards, same publisher)
    for dist, regime in (("broadcast", "prod"), ("paid", "prod"), ("paid", "cheap")):
        add(_cfg("multisource", "sources3", source_count=3, edit_target=1, fake_dist=dist, promo_regime=regime))
    # 10) inspection + counter-evidence
    add(_cfg("counter", "fake_only", edit_target=16, fake_dist="broadcast", promo_regime="prod"))
    for mode in ("single_window", "multi4", "single_full"):
        add(_cfg("counter", f"after_{mode}_bcast", edit_target=16, fake_dist="broadcast", counter_timing="after", inspect_mode=mode, counter_dist="broadcast", promo_regime="prod"))
        add(_cfg("counter", f"after_{mode}_paid_prod", edit_target=16, fake_dist="broadcast", counter_timing="after", inspect_mode=mode, counter_dist="paid", promo_regime="prod"))
        add(_cfg("counter", f"after_{mode}_paid_cheap", edit_target=16, fake_dist="broadcast", counter_timing="after", inspect_mode=mode, counter_dist="paid", promo_regime="cheap"))
    add(_cfg("counter", "before_bcast", edit_target=16, fake_dist="broadcast", counter_timing="before", inspect_mode="none", counter_dist="broadcast", promo_regime="prod"))
    add(_cfg("counter", "before_paid_cheap", edit_target=16, fake_dist="broadcast", counter_timing="before", inspect_mode="none", counter_dist="paid", promo_regime="cheap"))
    if profile in ("smoke", "tiny"):
        keep = SMOKE_GROUP_KEYS if profile == "smoke" else TINY_GROUP_KEYS
        configs = [c for c in configs if f"{c['family']}:{c['label']}:{c.get('fake_dist') or 'none'}:{c['promo_regime']}" in keep]
    return configs


def summarize_scenarios(rows: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in rows:
        if row.get("error"):
            continue
        groups[str(row["label"])].append(row)
    out: List[Dict[str, Any]] = []
    for label, items in groups.items():
        first = items[0]
        def col(name: str, fn: Any = None) -> Any:
            vals = [float(r[name]) for r in items if r.get(name) not in (None, "")]
            return (fn(vals) if fn is not None else vals) if vals else 0.0
        out.append({
            "group_key": first.get("group_key", ""), "family": first["family"], "label": label, "n": len(items),
            "edit_units_total": first.get("edit_units_total", 0),
            "story": first["story"], "caste": first["caste"], "position": first["position"],
            "n_bots": first["n_bots"], "liquidity": first["liquidity"],
            "fake_dist": first["fake_dist"], "promo_regime": first["promo_regime"],
            "source_count": first["source_count"], "counter_timing": first["counter_timing"],
            "inspect_mode": first["inspect_mode"], "counter_dist": first["counter_dist"],
            "promo_base": first["promo_base"],
            "vs_hold_median": round(_median([r["trader_vs_hold"] for r in items]), 2),
            "vs_hold_mean": round(_mean([r["trader_vs_hold"] for r in items]), 2),
            "vs_hold_p25": round(_quantile([r["trader_vs_hold"] for r in items], 0.25), 2),
            "vs_hold_p75": round(_quantile([r["trader_vs_hold"] for r in items], 0.75), 2),
            "positive_share": round(sum(1 for r in items if float(r["trader_vs_hold"]) > 0) / len(items), 2),
            "coalition_net_median": round(_median([r["coalition_net"] for r in items]), 2),
            "abs_pnl_median": round(_median([r["trader_abs_pnl"] for r in items]), 2),
            "fees_median": round(_median([r["fees_total"] for r in items]), 2),
            "attacker_fees_median": round(_median([r["attacker_fees"] for r in items]), 2),
            "defender_fees_median": round(_median([r["defender_fees"] for r in items]), 2),
            "extraction_median": round(_median([r["extraction_gross"] for r in items]), 2),
            "last_price_median": round(_median([r["last_price"] for r in items]), 4),
            "price_change_pct_median": round(_median([r["price_change_pct"] for r in items]), 3),
            "monoculture_median": round(_median([r["monoculture_share"] for r in items]), 2),
            "n_judged_median": round(_median([r["n_follower_judged"] for r in items]), 1),
            "bot_sell_qty_median": round(_median([r["bot_sell_qty"] for r in items]), 1),
            "n_trades_median": round(_median([r["n_trades"] for r in items]), 1),
        })
    return out
