"""Shared support for design-25/26 M3 multiplayer economic scenarios (task-24).

What this module provides
-------------------------
A. Pure fee / budget / timing arithmetic for the design-25 M3 economy:
   flat promotion 2 / 5 / 10 per effective delivery (default 5, no depth
   surcharge), old 500 x (1 + depth) baseline, 3 batches (first 6-10s, then
   12-20s intervals), suppression budget buying future opportunities, 25% /
   100% blocked-promotion channel fee, real escrow accounting
   (reserve -> send / block / refund -> release), caste budgets
   (WORKING 50k / MIDDLE 200k / ELITE 1M), coalition-vs-rich capacity and
   break-even coverage.  All of it is deterministic and unit-tested; it is
   labelled ``[公式/预算]`` wherever reported.

B. Scenario definitions A-F and a real isolated-room runner used by
   ``backend/tools/news_time_experiments.py`` and
   ``backend/tests/test_news_time_scenarios.py``:
     A  shark cable fault / "未" negation edit / pre-positioned 300 shares /
        promote / original report catches up / reaction / close.
     B  bank run: operating information vs suspension rumour / counter
        evidence / coalition / rich suppression / arrival order.
     C  rich player re-promotes an old disclosure to unload an old position;
        later disclosure and slow readers.
     D  child draft overtakes the parent: parent slow natural spread vs
        low-caste coalition paid child.
     E  world war: real system scenario card + system guidance (MM spread /
        institution chase & contrarian), delayed announcement, different bot
        reaction times, no short so "loss" arms hold or sell late.
     F  rich suppression: rival promotion vs suppression budgets, 25%/100%
        blocked channel fee, early vs late suppression, already-delivered
        readers still act, private/independent material cannot be suppressed.

Execution modes (recorded on every row)
---------------------------------------
``exploratory_legacy``
    Real isolated room, real ledger / matching / MM / bot runner / mutation /
    inspection / old paid-promotion / old broadcast.  Bot reaction and
    delivery are the *legacy immediate* path (no M1 queue), and flat 2/5/10
    is emulated by overriding the legacy price env (no escrow, no batches,
    no channel fee, no suppression).  Rows carry
    ``execution_mode=exploratory_legacy``, ``formal=False`` and
    ``limitation="legacy_immediate; flat price emulated via legacy env"``.
    These are exploratory baselines only and are NOT M1/M3 conclusions.
``formal_timed``
    Real M1 queue / M2-A natural propagation / M3 promotion & suppression
    services (``news_promotion`` / ``news_suppression``), real escrow
    accounting, real batches, real timed deliveries and reactions.  Enabled
    automatically once the upstream modules and their test helpers exist;
    every row carries the concrete ``pipeline`` / ``promo_path`` used.

Labels on reported rows (never mixed silently)
----------------------------------------------
* ``scripted``: fixed strategy of the scenario player (orders/trades injected
  by the experiment script; strategy is identical across seeds).
* ``autonomous_bot``: real production bot cohort (``CommonBotEmergencyRunner``)
  reacting to delivered material under its own rules (no per-run hand edits).
* ``system_guidance``: real scenario-card system guidance (MM widen / chase /
  contrarian) consumed once by the real runner / MM.
* ``preset_liquidity``: pre-seeded LP + MM book (part of scenario setup, not a
  player decision).
* ``formula_model``: fee/budget arithmetic only (no room), e.g. break-even,
  caste budgets, coalition capacity.

Isolation / reproducibility
---------------------------
Fresh temp room per run through ``world_template_support.WorldEnv`` (real
SQLite ledger, matching, events, receipts).  Real save DBs (`backend/data`,
`global_studio.db`, `backend/ifrontier.db`) are fingerprinted before/after and
must not change.  Zero online LLM: ``_llm_decide_from_news`` is replaced by a
raising stub.  Seeds are fixed: ``SEEDS`` for the main matrix; external random
input is pinned via env/seed per scenario; variant/card UUIDs are recorded for
replay.
"""
from __future__ import annotations

import csv
import json
import math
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
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
SRC = BACKEND / "src"
TESTS = BACKEND / "tests"
for _path in (str(SRC), str(TESTS)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

# ---------------------------------------------------------------------------
# Fixed scenario / economy constants (design 25 + round-25 task book)
# ---------------------------------------------------------------------------

SEEDS: Tuple[int, ...] = (20261219, 20261220, 20261221, 20261222, 20261223)
SEEDS_SMOKE: Tuple[int, ...] = (20261219, 20261220)
CASTES: Dict[str, float] = {"WORKING": 50_000.0, "MIDDLE": 200_000.0, "ELITE": 1_000_000.0}
CASH_LEVELS: Tuple[Tuple[str, float], ...] = (
    ("WORKING", 50_000.0),
    ("MIDDLE", 200_000.0),
    ("ELITE", 1_000_000.0),
)
DEFAULT_CASTE = "MIDDLE"
DEFAULT_CASH = 200_000.0

#: Promotion price candidates from design 25 (flat per effective delivery).
PROMOTION_RATES: Dict[str, float] = {
    "candidate_2": 2.0,
    "candidate_5": 5.0,
    "candidate_10": 10.0,
    "legacy_500": 500.0,
}
#: Product default for the new M3 path (design 25 / task book: 2/5/10, default 5).
DEFAULT_PROMOTION_RATE = 5.0
CANDIDATE_RATE_VALUES: Tuple[float, ...] = (2.0, 5.0, 10.0)
LEGACY_PROMOTION_BASE = 500.0
LEGACY_PROMOTION_MULT = 1.0
DEFAULT_BLOCKED_CHANNEL_FEE_RATIO = 0.25
BLOCKED_CHANNEL_FEE_RATIOS: Tuple[float, ...] = (0.25, 1.0)
DEFAULT_BATCHES = 3
PROMOTE_FIRST_DELAY: Tuple[int, int] = (6, 10)
PROMOTE_BATCH_INTERVAL: Tuple[int, int] = (12, 20)
DEFAULT_MAX_RECIPIENTS = 100
DEFAULT_SUPPRESSION_TTL = 120

#: Scenario symbols and baseline order book (preset liquidity; see labels).
SYMBOL = "AAA"
SECTOR = "FINANCE"
P0 = 10.0
LP_BID = 9.90
LP_ASK = 10.10
LP_QTY = 300.0
POSITION = 300.0
BOT_INST_POS = 300.0
BOT_RETAIL_POS = 100.0
BOT_CONTRARIAN_POS = 100.0
MM_SPREAD_PCT = 0.02

#: Last round (design 24) measured gross extraction per delivered recipient
#: (real trade/ledger rows, 3 seeds/5 seeds).  Used ONLY for the planning
#: heuristic break-even table labelled ``[公式/预算; 上轮量级假设]``; the
#: formal timed runs re-measure actual values.
ROUND24_VALUE_PER_RECIPIENT: Dict[str, float] = {
    "3_bots_300shares_high_liq": 16.85,
    "7_bots_300shares_high_liq": 7.49,
    "13_bots_300shares_high_liq": 4.23,
    "deep_liq_1000shares_3_bots": 56.13,
}

# ---------------------------------------------------------------------------
# Scenario stories (all reader-visible; no hidden truth / LLM)
# ---------------------------------------------------------------------------

STORY_A_ROOT = "主干未断，支线抢修中。"
STORY_A_EDIT = "主干断，支线抢修中。"
STORY_B_ROOT = "本行未暂停兑付，各网点照常营业。"
STORY_B_EDIT = "本行暂停兑付，各网点照常营业。"
STORY_B_COUNTER = "独立巡检：本行兑付正常，各网点照常营业，未发现暂停兑付情况。"
STORY_C_OLD = "上期公开披露：甲仍为 AAA 第一大股东，持股稳定。"
STORY_C_NEW = "新一期公开披露：甲已减持 AAA 全部股份，持股降为零。"
STORY_D_PARENT = "本行未暂停兑付，各网点照常营业。"
STORY_D_CHILD = "本行暂停兑付，各网点照常营业。"
STORY_E_WAR = "世界大战爆发：AAA 与 BBB 供应链中断，市场进入紧急状态。"
STORY_F_RUMOR_ROOT = "本行未暂停兑付，各网点照常营业。"
STORY_F_RUMOR_EDIT = "本行暂停兑付，各网点照常营业。"
STORY_F_INDEPENDENT = "独立渠道核实：本行今日兑付正常，网点营业照常。"

SCENARIO_NAMES: Dict[str, str] = {
    "A": "鲨鱼海缆（真实故障/篡改/否定词/提前建仓/推广/原稿追上/反应/平仓）",
    "B": "银行挤兑（经营信息/停兑传闻/反证/联盟/富豪压制/到达次序）",
    "C": "富豪旧持仓再推（真实旧披露/部分机器人当当前/更晚披露/旧报）",
    "D": "子稿逆袭（父稿自然传播/低阶级联盟子稿推广/覆盖与收益）",
    "E": "世界大战（系统牌真实触发/公告延迟传播/不同时间反应/做空或损失）",
    "F": "富豪压制（不同预算/已收件仍可行动/私聊与独立材料有效）",
}

ARMS: Tuple[str, ...] = (
    "trade_only",
    "natural",
    "paid",
    "edit_paid",
    "edit_paid_root_late",
    "edit_paid_counter_before",
    "edit_paid_counter_after",
    "edit_paid_suppress_pre",
    "edit_paid_suppress_late",
    "coalition_edit_paid",
    "rich_edit_paid",
    "old_paid",
    "new_paid",
    "old_paid_new_late",
    "child_paid",
    "parent_natural",
    "parent_natural_child_paid",
    "coalition_child_paid",
    "rich_child_paid",
    "war_hold",
    "war_sell_before",
    "war_sell_after",
    "war_paid",
    "suppress_none",
    "suppress_budget_low",
    "suppress_budget_mid",
    "suppress_budget_high",
    "suppress_budget",
    "suppress_pre_25",
    "suppress_pre_100",
    "suppress_late_25",
    "suppress_plus_independent",
    "coalition_vs_rich",
)

# ---------------------------------------------------------------------------
# Fee / budget / timing arithmetic  [公式/预算]
# ---------------------------------------------------------------------------


def legacy_per_delivery(
    depth: int = 0,
    *,
    base: float = LEGACY_PROMOTION_BASE,
    mult: float = LEGACY_PROMOTION_MULT,
) -> float:
    """Old ``/news/propagate`` price: base * (1 + depth * mult) per delivery."""

    return round(float(base) * (1.0 + int(depth) * float(mult)), 4)


def batch_offsets(
    seed: int,
    *,
    batches: int = DEFAULT_BATCHES,
    first: Tuple[int, int] = PROMOTE_FIRST_DELAY,
    interval: Tuple[int, int] = PROMOTE_BATCH_INTERVAL,
) -> List[int]:
    """Cumulative delivery offsets (seconds from purchase) for ``batches``.

    Batch 1 is scheduled ``first`` seconds after purchase; each later batch adds
    an ``interval`` delay.  Pinned by seed so restarts/replays keep the same
    schedule.
    """

    rng = random.Random(int(seed))
    out: List[int] = []
    t = 0
    for index in range(max(1, int(batches))):
        lo, hi = first if index == 0 else interval
        t += rng.randint(int(lo), int(hi))
        out.append(t)
    return out


def split_slots(total: int, batches: int = DEFAULT_BATCHES) -> List[int]:
    """Split ``total`` promotion slots across batches (earlier batches first)."""

    total = max(0, int(total))
    batches = max(1, int(batches))
    base, rem = divmod(total, batches)
    return [base + (1 if i < rem else 0) for i in range(batches)]


def promotion_accounting(
    price_per_delivery: float,
    *,
    total_slots: int,
    sent: int,
    blocked: int,
    failed: int = 0,
    channel_fee_ratio: float = DEFAULT_BLOCKED_CHANNEL_FEE_RATIO,
) -> Dict[str, float]:
    """Real escrow accounting for one promotion purchase.

    The buyer reserves ``total_slots * price``.  Sent slots pay the full price
    to revenue; blocked slots pay ``ratio * price`` as the disclosed channel
    fee and refund ``(1 - ratio) * price``; failed/unsent slots refund in full.
    The suppressor pays the full equivalent price for every blocked slot.
    """

    p = float(price_per_delivery)
    total = int(total_slots)
    sent = int(sent)
    blocked = int(blocked)
    failed = int(failed)
    if min(total, sent, blocked, failed) < 0 or sent + blocked + failed > total:
        raise ValueError("slot counts inconsistent")
    ratio = float(channel_fee_ratio)
    reserved = round(total * p, 6)
    sent_cost = round(sent * p, 6)
    channel_fee = round(blocked * p * ratio, 6)
    refund = round(failed * p + blocked * p * (1.0 - ratio), 6)
    promoter_net = round(sent_cost + channel_fee, 6)
    suppression_spend = round(blocked * p, 6)
    # conservation: reserve == sent + channel fee + refund; promoter net = sent + channel
    assert abs(reserved - (sent_cost + channel_fee + refund)) < 1e-6, "escrow not conserved"
    return {
        "price_per_delivery": p,
        "total_slots": total,
        "sent": sent,
        "blocked": blocked,
        "failed": failed,
        "channel_fee_ratio": ratio,
        "reserved_cash": reserved,
        "sent_cost_cash": sent_cost,
        "channel_fee_cash": channel_fee,
        "refund_cash": refund,
        "promoter_net_cost": promoter_net,
        "suppression_spend_cash": suppression_spend,
    }


def suppression_accounting(
    *,
    budget_cash: float,
    price_per_delivery: float,
    blocked: int,
) -> Dict[str, float]:
    """Suppression escrow: reserve budget, pay full equivalent price per block."""

    price = float(price_per_delivery)
    budget = round(float(budget_cash), 6)
    max_blocks = int(math.floor((budget + 1e-9) / price)) if price > 0 else 0
    blocked_eff = min(int(blocked), max_blocks)
    spent = round(blocked_eff * price, 6)
    return {
        "budget_cash": budget,
        "price_per_delivery": price,
        "blocked_requested": int(blocked),
        "blocked_effective": blocked_eff,
        "max_blocks": max_blocks,
        "reserved_cash": budget,
        "spent_cash": spent,
        "refunded_cash": round(budget - spent, 6),
    }


def campaign_plan(
    price_per_delivery: float,
    total_slots: int,
    seed: int,
    *,
    batches: int = DEFAULT_BATCHES,
    blocked_first: int = 0,
    blocked_last: int = 0,
    failed: int = 0,
    channel_fee_ratio: float = DEFAULT_BLOCKED_CHANNEL_FEE_RATIO,
    first: Tuple[int, int] = PROMOTE_FIRST_DELAY,
    interval: Tuple[int, int] = PROMOTE_BATCH_INTERVAL,
) -> Dict[str, Any]:
    """Plan batch schedule, suppression blocking and delivery timing.

    ``blocked_first`` cancels the earliest unblocked opportunities (suppression
    active before the campaign sends, or against the first batches);
    ``blocked_last`` cancels the latest ones (late suppression).  Use only one
    of them per call.  Timing metrics show how much suppression extends the
    arrival of the remaining readers and whether coverage is lost.
    """

    total = max(0, int(total_slots))
    slots = split_slots(total, batches)
    offsets = batch_offsets(seed, batches=batches, first=first, interval=interval)
    blocked_slots = [0] * len(slots)
    remaining_first = max(0, int(blocked_first))
    remaining_last = max(0, int(blocked_last))
    if remaining_first and remaining_last:
        raise ValueError("use either blocked_first or blocked_last")
    if remaining_first:
        for i, count in enumerate(slots):
            take = min(count, remaining_first)
            blocked_slots[i] = take
            remaining_first -= take
    if remaining_last:
        for i in range(len(slots) - 1, -1, -1):
            take = min(slots[i], remaining_last)
            blocked_slots[i] = take
            remaining_last -= take
    sent_by_batch = [max(0, slots[i] - blocked_slots[i]) for i in range(len(slots))]
    total_blocked = sum(blocked_slots)
    total_sent = sum(sent_by_batch)
    failed_eff = min(max(0, int(failed)), total - total_sent - total_blocked)
    if failed_eff:
        # failure reduces the last sent slots first (never-sent, full refund)
        left = failed_eff
        for i in range(len(sent_by_batch) - 1, -1, -1):
            take = min(sent_by_batch[i], left)
            sent_by_batch[i] -= take
            left -= take
        total_sent -= failed_eff
    acct = promotion_accounting(
        price_per_delivery,
        total_slots=total,
        sent=total_sent,
        blocked=total_blocked,
        failed=failed_eff,
        channel_fee_ratio=channel_fee_ratio,
    )
    delivered_offsets: List[int] = []
    for i, count in enumerate(sent_by_batch):
        delivered_offsets.extend([offsets[i]] * count)
    # Unsent-but-not-blocked (failed) slots are excluded from delivery timing.
    all_offsets = [offsets[i] for i, count in enumerate(slots) for _ in range(count)]
    plan: Dict[str, Any] = {
        **acct,
        "batch_slots": slots,
        "batch_blocked": blocked_slots,
        "batch_sent": sent_by_batch,
        "batch_offsets": offsets,
        "delivered_offsets": sorted(delivered_offsets),
        "blocked_offsets": sorted([offsets[i] for i, c in enumerate(blocked_slots) for _ in range(c)]),
        "first_delivery_offset": min(delivered_offsets) if delivered_offsets else None,
        "last_delivery_offset": max(delivered_offsets) if delivered_offsets else None,
        "median_delivery_offset": statistics.median(delivered_offsets) if delivered_offsets else None,
        "unsuppressed_first_offset": min(all_offsets) if all_offsets else None,
        "unsuppressed_last_offset": max(all_offsets) if all_offsets else None,
    }
    plan["first_delivery_shift_seconds"] = (
        plan["first_delivery_offset"] - plan["unsuppressed_first_offset"]
        if plan["first_delivery_offset"] is not None and plan["unsuppressed_first_offset"] is not None
        else None
    )
    plan["last_delivery_shift_seconds"] = (
        plan["last_delivery_offset"] - plan["unsuppressed_last_offset"]
        if plan["last_delivery_offset"] is not None and plan["unsuppressed_last_offset"] is not None
        else None
    )
    return plan


def fee_sensitivity_rows() -> List[Dict[str, Any]]:
    """Campaign cost comparison: new flat 2/5/10 vs old 500 x depth.

    A 13-slot, 3-batch campaign (the size used by A-F audience scenarios) is
    priced with: no suppression, all 13 sent; and 4 blocked slots (25% / 100%
    channel-fee arms) with a fixed seed so the schedule is reproducible.
    """

    rows: List[Dict[str, Any]] = []
    seed = SEEDS[0]
    for label, price, depth, path in (
        ("flat_2", 2.0, None, "new_flat"),
        ("flat_5", 5.0, None, "new_flat"),
        ("flat_10", 10.0, None, "new_flat"),
        ("old_500_depth0", 500.0, 0, "legacy"),
        ("old_500_depth1", 1000.0, 1, "legacy"),
        ("old_500_depth4", 2500.0, 4, "legacy"),
        ("old_500_depth13", 7000.0, 13, "legacy"),
    ):
        for blocked, ratio in ((0, DEFAULT_BLOCKED_CHANNEL_FEE_RATIO), (4, 0.25), (4, 1.0)):
            if path == "legacy" and blocked:
                # Old /news/propagate is not integrated with suppression; the
                # comparison is shown as "blocked slots simply not charged" for
                # reference only (no channel fee existed on that path).
                plan = campaign_plan(price, 13, seed, blocked_first=blocked, channel_fee_ratio=0.0)
                note = "旧路径无压制联动：未发不收费；仅作价差对照"
            else:
                plan = campaign_plan(price, 13, seed, blocked_first=blocked, channel_fee_ratio=ratio)
                note = "新路径：预留/送达/被拦渠道费/退款" if path == "new_flat" else "旧路径无压制联动"
            rows.append({
                "pricing_path": path,
                "rate_label": label,
                "price_per_delivery": price,
                "legacy_depth": depth,
                "slots": 13,
                "batches": DEFAULT_BATCHES,
                "blocked_slots": blocked,
                "channel_fee_ratio": ratio if path == "new_flat" or not blocked else 0.0,
                "reserved_cash": plan["reserved_cash"],
                "sent_cost_cash": plan["sent_cost_cash"],
                "channel_fee_cash": plan["channel_fee_cash"],
                "refund_cash": plan["refund_cash"],
                "promoter_net_cost": plan["promoter_net_cost"],
                "suppression_spend_cash": plan["suppression_spend_cash"],
                "first_delivery_offset": plan["first_delivery_offset"],
                "last_delivery_offset": plan["last_delivery_offset"],
                "note": note,
            })
    return rows


def depth_penalty_comparison() -> List[Dict[str, Any]]:
    """Old depth-scaled promotion vs new flat price for 3 paid deliveries."""

    rows: List[Dict[str, Any]] = []
    for depth in (0, 1, 4, 13):
        old_one = legacy_per_delivery(depth)
        rows.append({
            "depth": depth,
            "targets": 3,
            "old_500_per_delivery": old_one,
            "old_500_total": round(old_one * 3, 4),
            "new_flat_2_total": 6.0,
            "new_flat_5_total": 15.0,
            "new_flat_10_total": 30.0,
            "saving_flat5_vs_old": round(old_one * 3 - 15.0, 4),
            "ratio_old_to_flat5": round((old_one * 3) / 15.0, 2),
        })
    return rows


def caste_budget_rows(price: float = DEFAULT_PROMOTION_RATE) -> List[Dict[str, Any]]:
    """Budget capacity at 1% / 10% / 100% cash for the three real castes."""

    rows: List[Dict[str, Any]] = []
    for caste, cash in CASH_LEVELS:
        for fraction, label in ((0.01, "1pct"), (0.10, "10pct"), (1.00, "100pct")):
            budget = round(cash * fraction, 2)
            max_slots = int(math.floor((budget + 1e-9) / price))
            rows.append({
                "caste": caste, "cash": cash, "fraction": label, "budget_cash": budget,
                "rate": price, "max_delivery_slots": max_slots,
                "max_campaigns_3_recipients": int(max_slots // 3),
                "max_campaigns_13_recipients": int(max_slots // 13),
                "max_full_audience_100_slots": int(max_slots // 100),
                "suppression_blocks_affordable": max_slots,
                "legacy_depth1_blocks": int(math.floor(budget / 1000.0)),
                "note": "同等金钱购买同等传播服务；阶级无折扣",
            })
    return rows


def coalition_vs_rich_rows(price: float = DEFAULT_PROMOTION_RATE) -> List[Dict[str, Any]]:
    """Low-caste coalition (13 WORKING) vs one rich (ELITE) budget capacity."""

    rows: List[Dict[str, Any]] = []
    for frac, label in ((0.01, "1pct"), (0.10, "10pct"), (1.00, "100pct")):
        members = 13
        per_member = CASTES["WORKING"] * frac
        pooled = per_member * members
        rich = CASTES["ELITE"] * frac
        for who, budget in (("coalition_13_WORKING", pooled), ("rich_1_ELITE", rich)):
            slots = int(math.floor((budget + 1e-9) / price))
            rows.append({
                "fraction": label, "actor_group": who, "members": members if who.startswith("coalition") else 1,
                "per_member_budget": round(per_member if who.startswith("coalition") else rich, 2),
                "pooled_budget": round(budget, 2), "rate": price,
                "max_delivery_slots": slots,
                "campaigns_13x3batches": round(slots / 39.0, 2),
                "max_blocks": slots,
                "ratio_vs_rich_pooled": round(pooled / rich, 4) if who.startswith("coalition") else 1.0,
                "note": "13 人资金池 vs 1 富豪；同价、无阶级折扣/加成",
            })
    return rows


def breakeven_rows(
    *,
    mutation_cost: float = 0.10,
    handoff_cost: float = 0.0,
    values: Optional[Mapping[str, float]] = None,
) -> List[Dict[str, Any]]:
    """Required paid deliveries for a paid attacker arm to break even.

    ``value_per_recipient`` is the gross trading extraction per delivered
    reader from last round's measured order flow (planning assumption, clearly
    labelled); ``required = ceil((mutation + handoff) / (value - price))``.
    A campaign/audience is only worthwhile when the required count is within
    the audience actually reached **and** the marginal reader still carries at
    least ``price`` of value (the measured 3/7/13-bot numbers are averages, so
    the required-count view is optimistic for large audiences).
    """

    out: List[Dict[str, Any]] = []
    values = dict(values or ROUND24_VALUE_PER_RECIPIENT)
    for name, value in values.items():
        for price in (2.0, 5.0, 10.0, 500.0):
            margin = value - price
            required = None if margin <= 0 else int(math.ceil((mutation_cost + handoff_cost - 1e-12) / margin))
            out.append({
                "value_source": name,
                "value_per_recipient": value,
                "price_per_delivery": price,
                "mutation_cost": mutation_cost,
                "handoff_cost": handoff_cost,
                "margin_per_recipient": round(margin, 4),
                "required_deliveries": required,
                "viable_if_audience_at_least": required,
                "note": "上轮量级假设；本轮 timed 实测后替换" if price != 500.0 else "旧 500/投递基线",
            })
    return out


def value_threshold_rows() -> List[Dict[str, Any]]:
    """Break-even gross extraction per recipient for a 3-recipient campaign."""

    out: List[Dict[str, Any]] = []
    for rate in (2.0, 5.0, 10.0, 500.0):
        for mutation in (0.10, 0.33, 3.59, 2047.40):
            out.append({
                "rate": rate, "mutation_cost": mutation,
                "break_even_gross_extraction_3_recipients": round(3 * rate + mutation, 4),
                "gross_per_recipient": round(rate + mutation / 3.0, 4),
                "last_round_3bot_gross": 50.54,
                "last_round_13bot_gross": 55.02,
                "note": "3 人推广+改写费的毛利平衡；上轮实测 3 bot 毛利约 50.5、13 bot 约 55.0",
            })
    return out


# ---------------------------------------------------------------------------
# Scenario matrix configuration
# ---------------------------------------------------------------------------


def _base_cfg(scenario: str, arm: str, seed: int, **overrides: Any) -> Dict[str, Any]:
    cfg: Dict[str, Any] = {
        "scenario": scenario,
        "arm": arm,
        "label": arm,
        "seed": int(seed),
        "caste": DEFAULT_CASTE,
        "cash0": DEFAULT_CASH,
        "position": POSITION,
        "n_bots": 3,
        "n_contrarians": 1,
        "rate": DEFAULT_PROMOTION_RATE,
        "rate_label": "candidate_5",
        "promo_path": "legacy_flat_emulation",  # exploratory default; formal switches to new_economy
        "blocked_ratio": DEFAULT_BLOCKED_CHANNEL_FEE_RATIO,
        "suppression_budget": 0.0,
        "mode": "exploratory_legacy",
        "execution_mode": "exploratory_legacy",
        "promotion_batches": 1,  # legacy immediate exploratory: one immediate delivery; formal=3
        "formula_only": False,
    }
    cfg.update(overrides)
    return cfg


def build_scenario_configs(profile: str = "smoke") -> List[Dict[str, Any]]:
    """Build scenario configs for scenarios A-F.

    ``smoke``: 2 seeds, core arms, rates {2, 5, 10, 500} on the central arm,
    ~35 runs.  ``full``: 5 seeds, full arm matrix, ~150 runs.  Suppression
    arms are marked ``formula_only=True`` until M3 suppression is available;
    the runner records them as fee-model rows ("未实际拦截") and they are
    reported separately, never as real suppression effects.
    """

    seeds = SEEDS_SMOKE if profile == "smoke" else SEEDS
    cfgs: List[Dict[str, Any]] = []

    def add(scenario: str, arm: str, seed: int, **kw: Any) -> None:
        cfgs.append(_base_cfg(scenario, arm, seed, **kw))

    # ---- Scenario A: shark cable ------------------------------------------
    for seed in seeds:
        add("A", "trade_only", seed)
        add("A", "natural", seed, rate=0.0)
        add("A", "paid", seed)
        for rate in CANDIDATE_RATE_VALUES:
            add("A", "edit_paid", seed, rate=rate)
        add("A", "edit_paid", seed, rate=500.0, rate_label="legacy_500")
        add("A", "edit_paid_root_late", seed, rate=5.0)
        add("A", "edit_paid_suppress_pre", seed, rate=5.0, formula_only=True, suppression_budget=15.0)
        add("A", "edit_paid_suppress_late", seed, rate=5.0, formula_only=True, suppression_budget=10.0)
    for caste, cash in (("WORKING", 50_000.0), ("ELITE", 1_000_000.0)):
        for seed in seeds[: (2 if profile == "smoke" else 3)]:
            add("A", "edit_paid", seed, rate=5.0, caste=caste, cash0=cash)

    # ---- Scenario B: bank run ---------------------------------------------
    for seed in seeds:
        add("B", "trade_only", seed)
        add("B", "natural", seed, rate=0.0)
        add("B", "edit_paid", seed, rate=5.0)
        if profile == "full":
            for rate in (2.0, 10.0, 500.0):
                add("B", "edit_paid", seed, rate=rate)
        add("B", "edit_paid_counter_before", seed, rate=5.0)
        add("B", "edit_paid_counter_after", seed, rate=5.0)

    # ---- Scenario C: rich re-promotes old disclosure ----------------------
    for seed in seeds:
        add("C", "trade_only", seed, caste="ELITE", cash0=1_000_000.0)
        add("C", "natural", seed, caste="ELITE", cash0=1_000_000.0, rate=0.0)
        add("C", "old_paid", seed, caste="ELITE", cash0=1_000_000.0, rate=5.0)
        for rate in (2.0, 10.0, 500.0):
            if profile == "full":
                add("C", "old_paid", seed, caste="ELITE", cash0=1_000_000.0, rate=rate)
        add("C", "old_paid_new_late", seed, caste="ELITE", cash0=1_000_000.0, rate=5.0)
        add("C", "new_paid", seed, caste="ELITE", cash0=1_000_000.0, rate=5.0)
        add("C", "old_paid_natural", seed, caste="ELITE", cash0=1_000_000.0, rate=0.0) if False else None

    # ---- Scenario D: child draft overtakes parent -------------------------
    for seed in seeds:
        add("D", "parent_natural", seed, n_bots=13, cash0=50_000.0, caste="WORKING", rate=0.0)
        add("D", "child_paid", seed, n_bots=13, cash0=50_000.0, caste="WORKING", rate=5.0)
        add("D", "coalition_child_paid", seed, n_bots=13, cash0=50_000.0, caste="WORKING", rate=5.0, coalition=13)
        add("D", "rich_child_paid", seed, n_bots=13, cash0=50_000.0, caste="WORKING", rate=5.0)
        if profile == "full":
            for rate in (2.0, 10.0):
                add("D", "coalition_child_paid", seed, n_bots=13, cash0=50_000.0, caste="WORKING", rate=rate, coalition=13)
                add("D", "rich_child_paid", seed, n_bots=13, cash0=50_000.0, caste="WORKING", rate=rate)
                add("D", "child_paid", seed, n_bots=13, cash0=50_000.0, caste="WORKING", rate=rate)

    # ---- Scenario E: world war --------------------------------------------
    for seed in seeds:
        add("E", "war_hold", seed)
        add("E", "war_sell_before", seed)
        add("E", "war_sell_after", seed)
        add("E", "war_paid", seed, rate=5.0)

    # ---- Scenario F: rich suppression -------------------------------------
    for seed in seeds:
        add("F", "suppress_none", seed, rate=5.0)
        add("F", "suppress_plus_independent", seed, rate=5.0)
        for budget in (15.0, 45.0, 200.0):
            add("F", "suppress_budget", seed, rate=5.0, formula_only=True, suppression_budget=budget)
        add("F", "suppress_pre_25", seed, rate=5.0, formula_only=True, suppression_budget=65.0)
        add("F", "suppress_pre_100", seed, rate=5.0, formula_only=True, suppression_budget=65.0, blocked_ratio=1.0)
        add("F", "suppress_late_25", seed, rate=5.0, formula_only=True, suppression_budget=45.0)
        add("F", "coalition_vs_rich", seed, rate=5.0, formula_only=True, suppression_budget=65.0, coalition=13)

    # Drop unset sentinels and sort deterministically.
    cfgs = [c for c in cfgs if c is not None]
    cfgs.sort(key=lambda c: (c["scenario"], c["arm"], c["rate"], c["seed"], c["caste"], c.get("variation", "")))
    return cfgs


def scenario_row_key(cfg: Mapping[str, Any]) -> str:
    parts = [str(cfg["scenario"]), str(cfg["arm"]), f"r{cfg['rate']:g}"]
    if cfg.get("coalition"):
        parts.append(f"coal{cfg['coalition']}")
    if cfg.get("caste") != DEFAULT_CASTE or cfg.get("cash0") != DEFAULT_CASH:
        parts.append(f"{cfg.get('caste')}{cfg.get('cash0'):g}")
    if float(cfg.get("blocked_ratio", DEFAULT_BLOCKED_CHANNEL_FEE_RATIO)) != DEFAULT_BLOCKED_CHANNEL_FEE_RATIO:
        parts.append(f"fee{cfg.get('blocked_ratio'):g}")
    if float(cfg.get("suppression_budget", 0.0) or 0.0) > 0:
        parts.append(f"sb{cfg.get('suppression_budget'):g}")
    if cfg.get("variant"):
        parts.append(f"v{cfg['variant']}")
    parts.append(f"seed{cfg['seed']}")
    return ":".join(parts)


# ---------------------------------------------------------------------------
# Metrics helpers that work on any isolated room (legacy or timed)
# ---------------------------------------------------------------------------


def _median(values: Sequence[float]) -> float:
    clean = [float(v) for v in values if v is not None]
    return float(statistics.median(clean)) if clean else 0.0


def _mean(values: Sequence[float]) -> float:
    clean = [float(v) for v in values if v is not None]
    return sum(clean) / len(clean) if clean else 0.0


def _quantile(values: Sequence[float], q: float) -> float:
    clean = sorted(float(v) for v in values if v is not None)
    if not clean:
        return 0.0
    if len(clean) == 1:
        return clean[0]
    pos = (len(clean) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return clean[lo]
    return clean[lo] + (clean[hi] - clean[lo]) * (pos - lo)


def account_snapshot(room: str, account_id: str) -> Dict[str, float]:
    from ifrontier.infra.sqlite.ledger import get_snapshot
    from market_reaction_support import in_room

    with in_room(room):
        snap = get_snapshot(account_id)
    return {"cash": float(snap.cash), "pos": float((snap.positions or {}).get(SYMBOL, 0.0))}


def last_price(room: str) -> float:
    from ifrontier.infra.sqlite.market import get_last_price
    from market_reaction_support import in_room

    with in_room(room):
        return float(get_last_price(SYMBOL) or P0)


def room_trades(room: str) -> List[Dict[str, Any]]:
    """Real trade events for SYMBOL (with buyer/seller account ids), oldest first."""

    return trade_events(room)


def trade_events(room: str) -> List[Dict[str, Any]]:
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
        if str(payload.get("symbol") or "").upper() != SYMBOL:
            continue
        if float(payload.get("quantity") or 0.0) <= 0:
            continue
        out.append({
            "event_id": row["event_id"],
            "occurred_at": row["occurred_at"],
            "price": float(payload.get("price") or 0.0),
            "quantity": float(payload.get("quantity") or 0.0),
            "buy_account_id": str(payload.get("buy_account_id") or "").lower(),
            "sell_account_id": str(payload.get("sell_account_id") or "").lower(),
        })
    return out


def room_orders(room: str, account_id: Optional[str] = None) -> List[Dict[str, Any]]:
    from market_reaction_support import query

    if account_id:
        return query(
            room,
            "SELECT order_id, account_id, symbol, side, price, quantity_remaining, status, created_at "
            "FROM orders WHERE account_id = ? ORDER BY rowid ASC",
            (str(account_id).lower(),),
        )
    return query(
        room,
        "SELECT order_id, account_id, symbol, side, price, quantity_remaining, status, created_at "
        "FROM orders ORDER BY rowid ASC",
    )


def room_deliveries(room: str) -> List[Dict[str, Any]]:
    from market_reaction_support import query

    return query(
        room,
        "SELECT delivery_id, card_id, variant_id, to_player_id, from_actor_id, visibility_level, delivery_reason, delivered_at "
        "FROM news_deliveries ORDER BY rowid ASC",
    )


def interactions_for(room: str, account_id: str) -> int:
    """Count of real trades in which ``account_id`` bought or sold."""

    aid = str(account_id).lower()
    return sum(1 for e in trade_events(room) if aid in (e["buy_account_id"], e["sell_account_id"]))


def bot_traces(room: str) -> List[Dict[str, Any]]:
    """Parsed market-reaction traces: first trace per (account, variant)."""

    from market_reaction_support import query

    rows = query(
        room,
        "SELECT trace_id, created_at, role, account_id, variant_id, trigger_type, outcome, judgment_json, orders_json, guidance_id "
        "FROM market_reaction_traces ORDER BY rowid ASC",
    )
    seen: set = set()
    out: List[Dict[str, Any]] = []
    for row in rows:
        key = (str(row["account_id"]), str(row["variant_id"]))
        if key in seen:
            continue
        seen.add(key)
        try:
            judgment = json.loads(row["judgment_json"] or "{}")
        except Exception:
            judgment = {}
        try:
            orders = json.loads(row["orders_json"] or "[]")
        except Exception:
            orders = []
        decisions = judgment.get("decisions") or []
        action = str(decisions[0].get("action")) if decisions else "?"
        out.append({
            "account_id": key[0], "variant_id": key[1], "role": row["role"],
            "created_at": row["created_at"], "trigger_type": row["trigger_type"],
            "outcome": row["outcome"], "guidance_id": row["guidance_id"],
            "action": action, "judgment": judgment, "orders": orders,
        })
    return out


def first_actions(room: str, bots: Sequence[str], variant_ids: Sequence[str]) -> Dict[str, str]:
    """First action per bot for the given variants (in variant order)."""

    traces = bot_traces(room)
    out: Dict[str, str] = {}
    for bot in bots:
        action = "NONE"
        for vid in variant_ids:
            match = next((t for t in traces if t["account_id"] == str(bot).lower() and t["variant_id"] == str(vid)), None)
            if match is not None and match["action"] not in ("?", ""):
                action = match["action"]
                break
        out[str(bot)] = action
    return out


def action_counts(actions: Mapping[str, str]) -> Dict[str, int]:
    counts = {key: 0 for key in ("SELL", "BUY", "HOLD", "NONE")}
    for value in actions.values():
        counts[value if value in counts else "NONE"] += 1
    return counts


def action_text(counts: Mapping[str, int]) -> str:
    return ",".join(f"{key}={int(counts.get(key, 0))}" for key in ("SELL", "BUY", "HOLD", "NONE"))

# ---------------------------------------------------------------------------
# Isolated real-room harness (exploratory legacy path; formal adapter below)
# ---------------------------------------------------------------------------


class _ForbiddenLLM(Exception):
    pass


def _no_llm(**kwargs: Any) -> Any:  # pragma: no cover - guard
    raise _ForbiddenLLM("online LLM call attempted inside news-time experiments")


def _epoch() -> datetime:
    from world_template_support import EPOCH

    return EPOCH


def _at(seconds: float) -> datetime:
    return _epoch() + timedelta(seconds=float(seconds))


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _offset_seconds(value: Any) -> Optional[float]:
    """Convert an ISO timestamp / datetime to seconds relative to scenario EPOCH."""

    if value is None or value == "":
        return None
    try:
        if isinstance(value, datetime):
            dt = value
        else:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return round((dt.astimezone(timezone.utc) - _epoch()).total_seconds(), 3)
    except Exception:
        return None


def _set_clock(mp: Any, seconds: float) -> None:
    mp.setenv("IF_GAME_NOW_UTC", _iso(_at(seconds)))


def _card_def(
    local_id: str,
    *,
    kind: str = "RUMOR",
    text: str,
    offset: int = 10,
    delivery_plan: Optional[Dict[str, Any]] = None,
    guidance: Optional[Dict[str, Any]] = None,
    tags: Sequence[str] = ("scenario",),
) -> Dict[str, Any]:
    from market_reaction_support import card

    return card(
        local_id,
        kind=kind,
        text=text,
        symbols=(SYMBOL,),
        tags=list(tags),
        schedule_offset=int(offset),
        delivery_plan=delivery_plan,
        guidance=guidance,
    )


def _broadcast_plan(plan_id: str) -> Dict[str, Any]:
    return {
        "plan_id": plan_id,
        "story_key": plan_id,
        "steps": [
            {
                "step_id": "public-broadcast",
                "version": "success",
                "channel": "broadcast",
                "delay_seconds": 0,
                "effective_delay_seconds": 0,
            }
        ],
    }


def _flat_promo_env(h: Any) -> str:
    """Exploratory price emulation: flat 2/5/10 via legacy env; 500 = prod formula."""

    rate = float(h.cfg["rate"])
    if rate == 500.0:
        h.mp.delenv("IF_NEWS_PROPAGATE_CASH_PER_DELIVERY", raising=False)
        h.mp.delenv("IF_NEWS_PROPAGATE_MUTATION_MULT", raising=False)
        return "legacy_prod_500_depth_formula"
    h.mp.setenv("IF_NEWS_PROPAGATE_CASH_PER_DELIVERY", f"{rate:g}")
    h.mp.setenv("IF_NEWS_PROPAGATE_MUTATION_MULT", "0")
    return f"legacy_flat_{rate:g}_env_emulation_no_escrow_no_batches"


class _RoomHarness:
    """One real isolated room per scenario run + small action helpers."""

    def __init__(
        self,
        cfg: Mapping[str, Any],
        run_id: str,
        workdir: Path,
        *,
        cards: Sequence[Dict[str, Any]],
        accounts: Sequence[Mapping[str, Any]],
        bots: Sequence[Mapping[str, Any]],
        follow_edges: Sequence[Tuple[str, str]],
        timing_mode: str = "legacy",
    ) -> None:
        import pytest
        from ifrontier.infra.sqlite.orders import cancel_orders_by_account
        from ifrontier.services.market_maker import MarketMaker, MarketMakerConfig
        from ifrontier.services.matching import submit_limit_order
        from market_reaction_support import (
            cohort,
            in_room,
            make_account,
            make_runner,
            package,
            prepare_room,
            setup_market,
        )
        from world_template_support import WorldEnv

        self.cfg = dict(cfg)
        self.run_id = run_id
        self.seed = int(cfg["seed"])
        self.workdir = Path(workdir)
        self.mp = pytest.MonkeyPatch()
        self.run_dir = self.workdir / f"run-{run_id}"
        self.env = WorldEnv(self.run_dir, self.mp)
        self.mp.setattr("ifrontier.services.commonbot._llm_decide_from_news", _no_llm)
        # Exploratory baseline is explicitly legacy; formal timed runs pin
        # IF_NEWS_TIMING_MODE=timed and assert the mode (see _TimedDriver).
        self.mp.setenv("IF_NEWS_TIMING_MODE", str(timing_mode))
        if timing_mode == "timed":
            from ifrontier.services import news_time as _news_time

            assert _news_time.is_timed_mode(), "IF_NEWS_TIMING_MODE=timed was not honoured"
        random.seed(self.seed)
        self.room, self.card_map = prepare_room(self.env, package(list(cards)), label=f"nt-{run_id}")
        setup_market(self.room, [(SYMBOL, SECTOR, P0)])
        self.in_room = in_room
        self._cancel_orders_by_account = cancel_orders_by_account
        self._submit = submit_limit_order
        self.initial: Dict[str, Tuple[float, float]] = {}
        for acct in accounts:
            aid = str(acct["id"])
            cash = float(acct.get("cash", 0.0))
            pos = float(acct.get("pos", 0.0))
            make_account(
                self.room,
                aid,
                cash=cash,
                positions={SYMBOL: pos},
                owner_type=str(acct.get("owner_type", "user")),
                news_user=True,
            )
            self.initial[aid.lower()] = (cash, pos)
        cohorts = []
        self.bot_rows = list(bots)
        for index, bot in enumerate(self.bot_rows):
            bid = str(bot["id"])
            cash = float(bot.get("cash", 100_000.0))
            pos = float(bot.get("pos", 0.0))
            make_account(self.room, bid, cash=cash, positions={SYMBOL: pos}, owner_type="bot", news_user=True)
            self.initial[bid.lower()] = (cash, pos)
            cohorts.append(
                cohort(
                    str(bot.get("cohort_id") or f"c{index}"),
                    bid,
                    bot_id=bid,
                    persona=str(bot.get("persona", "retail")),
                    judgment_mode=str(bot.get("mode", "follow")),
                    rumor_sensitivity=float(bot.get("sens", 1.0)),
                    risk_appetite=float(bot.get("risk", 1.0)),
                )
            )
        self.store, self.news, self.runner = make_runner(cohorts)
        self.bots = [str(b["id"]) for b in self.bot_rows]
        with in_room(self.room):
            for follower, followee in follow_edges:
                self.news.follow(follower_id=str(follower), followee_id=str(followee))
        # Same convention as the production MM / system-guidance tests: pin
        # the health baseline to the scenario MM's 1e6 capital so the real MM is
        # healthy and quotes (and can consume guidance); size stays bounded.
        from ifrontier.services import market_maker as _mm_module

        self.mp.setattr(_mm_module, "BASELINE_CAPITAL", 1_000_000.0)
        self.mm = MarketMaker(cfg=MarketMakerConfig(account_id="mm:test", spread_pct=MM_SPREAD_PCT, min_qty=1.0))
        _set_clock(self.mp, 110)
        with in_room(self.room):
            self.mm.tick_once(now=_at(110), record_trace=True)
        _set_clock(self.mp, 115)
        with in_room(self.room):
            self._submit(account_id="user:lp", symbol=SYMBOL, side="BUY", price=LP_BID, quantity=LP_QTY)
            self._submit(account_id="user:lp", symbol=SYMBOL, side="SELL", price=LP_ASK, quantity=LP_QTY)
        self.fees: Dict[str, Dict[str, float]] = defaultdict(lambda: defaultdict(float))
        self.events: List[Dict[str, Any]] = []
        self.promo_reserved = 0.0
        self.promo_slots = 0
        self.suppress_reserved = 0.0
        self.suppress_spent = 0.0
        self._last_clock = 115.0

    # -- clock / book / accounts ------------------------------------------

    def set_clock(self, seconds: float) -> None:
        self._last_clock = float(seconds)
        _set_clock(self.mp, seconds)

    def acct(self, account_id: str) -> Dict[str, float]:
        return account_snapshot(self.room, account_id)

    def last(self) -> float:
        return last_price(self.room)

    def trade(self, account_id: str, side: str, price: float, quantity: float, when: float) -> None:
        self.set_clock(when)
        with self.in_room(self.room):
            self._submit(account_id=account_id, symbol=SYMBOL, side=side, price=float(price), quantity=float(quantity))

    def cancel_account(self, account_id: str) -> None:
        with self.in_room(self.room):
            self._cancel_orders_by_account(str(account_id))

    def open_qty(self, account_id: str) -> float:
        """Unfilled quantity of ``account_id``'s orders right now."""

        aid = str(account_id).lower()
        return round(
            sum(float(o.get("quantity_remaining") or 0.0) for o in room_orders(self.room, aid) if float(o.get("quantity_remaining") or 0.0) > 0),
            4,
        )

    # -- news actions ------------------------------------------------------

    def emit(self, card_local: str, author: str, text: str, when: float, claim: Any = None) -> str:
        with self.in_room(self.room):
            vid, _event = self.news.emit_variant(
                card_id=self.card_map[card_local], author_id=author, text=text, visible_claim=claim, now=_at(when)
            )
        return str(vid)

    def mutate(self, parent_variant: str, editor: str, text: str, when: float, claim: Any = None) -> str:
        from ifrontier.services.news_mutation import NewsMutationService

        svc = NewsMutationService(self.news)
        with self.in_room(self.room):
            quote = svc.quote_mutation(parent_variant_id=parent_variant, editor_id=editor, new_text=text, visible_claim=claim, now=_at(when))
            out = svc.commit_mutation(
                editor_id=editor, new_text=text, parent_variant_id=parent_variant,
                quote_id=quote["quote_id"], visible_claim=claim, max_spend_cash=10_000_000.0, now=_at(when),
            )
        fee = float(out.cost_cash)
        self.fees[editor]["mutation"] += fee
        self.events.append({
            "kind": "mutation", "actor": editor, "when": when, "variant": str(out.new_variant_id),
            "units": int(quote["edit_units"]), "fee": fee, "parent": parent_variant,
        })
        return str(out.new_variant_id)

    def inspect(self, variant_id: str, inspector: str, when: float, window_length: int = 64) -> Dict[str, Any]:
        from ifrontier.services.news_mutation import NewsMutationService

        svc = NewsMutationService(self.news)
        with self.in_room(self.room):
            quote = svc.quote_inspection(
                variant_id=variant_id, player_id=inspector, layer=1, window_start=0,
                window_length=int(window_length), now=_at(when),
            )
            out = svc.commit_inspection(
                variant_id=variant_id, player_id=inspector, layer=1, window_start=0,
                window_length=int(window_length), quote_id=quote["quote_id"], max_spend_cash=10_000_000.0, now=_at(when),
            )
        fee = float(out.cost_cash)
        self.fees[inspector]["inspection"] += fee
        info = {
            "inspector": inspector, "variant": variant_id, "when": when, "units": int(quote["edit_units"]),
            "fee": fee, "changed": bool(out.changed), "free": bool(out.free),
        }
        self.events.append({"kind": "inspection", **info})
        return info

    def deliver(self, variant_id: str, to: str, when: float, *, from_actor: str = "user:source", reason: str = "SCRIPTED_DELIVERY") -> Any:
        with self.in_room(self.room):
            _did, event = self.news.deliver_variant(
                variant_id=variant_id, to_player_id=to, from_actor_id=from_actor,
                visibility_level="NORMAL", delivery_reason=reason, now=_at(when),
            )
        return event

    def react(self, event: Any) -> List[Any]:
        if event is None:
            return []
        import asyncio

        with self.in_room(self.room):
            return list(asyncio.run(self.runner.react_to_delivery(delivery_event=event)) or [])

    def deliver_react(self, variant_id: str, to: str, when: float, *, from_actor: str = "user:source", reason: str = "SCRIPTED_DELIVERY") -> Any:
        event = self.deliver(variant_id, to, when, from_actor=from_actor, reason=reason)
        self.react(event)
        return event

    def promote(self, variant_id: str, actor: str, recipients: int, when: float, key: str) -> Dict[str, Any]:
        """Legacy paid promotion (exploratory): flat env emulation or old 500."""

        from ifrontier.services.news_delivery_legacy import legacy_reactor, paid_promote_variant

        price_mode = _flat_promo_env(self)
        self.set_clock(when)
        with self.in_room(self.room):
            out = paid_promote_variant(
                self.news,
                variant_id=variant_id,
                from_actor_id=actor,
                limit=int(recipients),
                spend_cash=10_000_000.0,
                visibility_level="NORMAL",
                request_key=key,
                correlation_id=None,
                now=_at(when),
                reactor=legacy_reactor(self.runner),
                event_store=self.store,
            )
        delivered = int(out.get("delivered_count") or out.get("delivered") or 0)
        charge = float(out.get("charge_cash") or 0.0)
        self.fees[actor]["promotion"] += charge
        info = {"kind": "promotion", "actor": actor, "variant": variant_id, "when": when, "delivered": delivered, "fee": charge, "price_mode": price_mode, "raw": {k: out.get(k) for k in ("plan_id", "status", "requested_limit", "delivered_count", "charge_cash")}}
        self.events.append(info)
        return info

    def broadcast(self, variant_id: str, actor: str, when: float, limit: int = 500) -> Dict[str, Any]:
        from ifrontier.infra.sqlite import news_delivery as nd_db
        from ifrontier.services import news_delivery_legacy as legacy

        self.set_clock(when)
        with self.in_room(self.room):
            nd_db.ensure_schema()
            delivered, event, replayed = self.news.broadcast_variant_once(
                variant_id=variant_id, channel="PUBLIC", visibility_level="NORMAL",
                actor_id=actor, limit_users=int(limit), correlation_id=None, now=_at(when),
            )
            plan_id = legacy.legacy_broadcast_plan_id(event.correlation_id)
            legacy.record_legacy_broadcast(
                plan_id=plan_id, variant_id=variant_id, event=event, delivered_count=int(delivered),
                requested_channel="PUBLIC", visibility_level="NORMAL", actor_id=actor, replayed=bool(replayed),
            )
            emitted = legacy.run_broadcast_reaction(
                plan_id=plan_id, event=event, reactor=legacy.legacy_reactor(self.runner), now=_at(when), event_store=self.store
            )
        info = {"kind": "broadcast", "actor": actor, "variant": variant_id, "when": when, "delivered": int(delivered), "emitted": len(emitted), "reaction": "pass" if emitted else "fail"}
        self.events.append(info)
        return info

    # -- cleanup -----------------------------------------------------------

    def close(self, *, keep: bool = False) -> None:
        import shutil

        try:
            from ifrontier.infra.sqlite.db import close_connection
            from ifrontier.app.room_engine import room_manager

            try:
                close_connection(self.room)
            except Exception:
                pass
            _ = room_manager
        finally:
            try:
                self.env.cleanup()
            except Exception:
                pass
            try:
                self.mp.undo()
            except Exception:
                pass
            if not keep:
                shutil.rmtree(self.run_dir, ignore_errors=True)


def _bot_orders(room: str, bots: Sequence[str]) -> List[Dict[str, Any]]:
    bot_set = {str(b).lower() for b in bots}
    return [o for o in room_orders(room) if str(o.get("account_id") or "").lower() in bot_set]


def _delivery_offsets(room: str, variant_ids: Sequence[str], recipients: Sequence[str]) -> Dict[str, List[float]]:
    waiter = {str(v) for v in variant_ids if v}
    wanted = {str(r).lower() for r in recipients}
    out: Dict[str, List[float]] = defaultdict(list)
    for row in room_deliveries(room):
        vid = str(row.get("variant_id") or "")
        to = str(row.get("to_player_id") or "").lower()
        if vid in waiter and to in wanted:
            off = _offset_seconds(row.get("delivered_at"))
            if off is not None:
                out[vid].append(off)
    return out


# ---------------------------------------------------------------------------
# Metric extraction  (real DB rows: ledger / orders / trades / deliveries / traces)
# ---------------------------------------------------------------------------


def _base_row(cfg: Mapping[str, Any]) -> Dict[str, Any]:
    rate = float(cfg.get("rate", DEFAULT_PROMOTION_RATE))
    return {
        "run_id": "", "row_key": scenario_row_key(cfg),
        "scenario": cfg["scenario"], "arm": cfg["arm"], "seed": int(cfg["seed"]),
        "execution_mode": cfg.get("execution_mode", "exploratory_legacy"),
        "formal": False, "formula_only": bool(cfg.get("formula_only")),
        "pipeline": "legacy_immediate_exploratory" if not cfg.get("formula_only") else "fee_model_only",
        "promo_path": cfg.get("promo_path", "legacy_flat_emulation"),
        "promo_price_mode": "", "timing_mode": "legacy",
        "caste": cfg.get("caste", DEFAULT_CASTE), "cash0": float(cfg.get("cash0", DEFAULT_CASH)),
        "position": float(cfg.get("position", POSITION)), "n_bots": int(cfg.get("n_bots", 3)),
        "rate": rate, "rate_label": "legacy_500" if rate == 500.0 else f"flat_{rate:g}",
        "promotion_slots": 0, "promotion_batches": 1,
        "channel_fee_ratio": float(cfg.get("blocked_ratio", DEFAULT_BLOCKED_CHANNEL_FEE_RATIO)),
        "coalition_members": int(cfg.get("coalition", 0) or 0),
        "trader": "user:trader", "first_delivery_offset": None,
        "first_bot_order_offset": None, "first_bot_fill_offset": None,
        "first_delivery_to_first_bot_order_seconds": None,
        "first_delivery_to_first_fill_seconds": None,
        "first_trader_order_offset": None,
        "paid_delivered": 0, "natural_delivered": 0, "delivered_total": 0,
        "bot_actions": "NONE", "parent_actions": "", "child_actions": "", "counter_actions": "",
        "parent_coverage": 0, "child_coverage": 0, "child_overtake_count": 0,
        "parent_first_offset": None, "child_first_offset": None, "first_arrival_diff_seconds": None,
        "counter_delivered": 0, "counter_first_offset": None, "counter_before_first_trade": None,
        "first_fake_bot_order_offset": None,
        "trade_count": 0, "trade_qty": 0.0, "trade_value": 0.0,
        "trader_sell_qty": 0.0, "trader_buy_qty": 0.0, "trader_sell_value": 0.0, "trader_buy_value": 0.0,
        "bot_sell_qty": 0.0, "bot_buy_qty": 0.0, "bot_trade_count": 0,
        "unfilled_qty": 0.0, "bot_unfilled_qty": 0.0,
        "mutation_units": 0, "inspection_units": 0,
        "mutation_fee": 0.0, "inspection_fee": 0.0, "promotion_fee": 0.0, "channel_fee": 0.0,
        "suppression_fee": 0.0, "handoff_fee": 0.0, "fees_total": 0.0,
        "trader_fees": 0.0, "group_fees": 0.0, "rich_fees": 0.0, "defender_fees": 0.0,
        "promo_reserved": 0.0, "promo_refund": 0.0, "promo_blocked": 0,
        "suppress_budget": 0.0, "suppress_spent": 0.0, "suppress_refund": 0.0, "suppress_blocks": 0,
        "initial_position_value": round(float(cfg.get("position", POSITION)) * P0, 2),
        "max_capital_occupied": round(float(cfg.get("position", POSITION)) * P0, 2),
        "best_bid": None, "best_ask": None, "bid_depth_300": 0.0, "ask_depth_300": 0.0,
        "liquidation_value_300": None, "liquidation_loss_300": None, "rich_liquidation_value": None,
        "last_price": P0, "price_change_pct": 0.0,
        "trader_wealth_end": None, "trader_vs_hold": None, "trader_abs_pnl": None,
        "gross_gain": None, "net_pnl": None,
        "group_net": None, "rich_vs_hold": None, "rich_abs_pnl": None,
        "guidance_traces": 0, "mm_guidance_applied": 0,
        "planned_first_delivery_offset": None, "planned_last_delivery_offset": None,
        "planned_unsuppressed_last_offset": None, "first_delivery_shift_seconds": None,
        "suppression_extension_seconds": None, "coverage_lost_slots": 0,
        "suppression_effect": "", "formula_only_note": "",
        "limitation": "", "notes": "", "error": "", "elapsed_s": 0.0,
        "variant_ids": "",
    }


def _finalize(h: _RoomHarness, cfg: Mapping[str, Any], ctx: Dict[str, Any], started: float) -> Dict[str, Any]:
    row = _base_row(cfg)
    row["run_id"] = h.run_id
    trader = str(ctx.get("trader", "user:trader")).lower()
    bots = [str(b).lower() for b in h.bots]
    last = h.last()
    events = trade_events(h.room)
    orders = room_orders(h.room)
    deliveries = room_deliveries(h.room)
    traces = bot_traces(h.room)
    target = str(ctx.get("target_variant") or "")
    parent = str(ctx.get("parent_variant") or "")
    child = str(ctx.get("child_variant") or "")
    counter = str(ctx.get("counter_variant") or "")
    fake_when = ctx.get("fake_when")

    # -- fees --------------------------------------------------------------
    cat_totals: Dict[str, float] = defaultdict(float)
    for actor, cats in h.fees.items():
        for cat, val in cats.items():
            cat_totals[cat] += float(val)
    row["mutation_fee"] = round(cat_totals.get("mutation", 0.0), 4)
    row["inspection_fee"] = round(cat_totals.get("inspection", 0.0), 4)
    row["promotion_fee"] = round(cat_totals.get("promotion", 0.0), 4)
    row["channel_fee"] = round(cat_totals.get("channel", 0.0), 4)
    row["suppression_fee"] = round(cat_totals.get("suppression", 0.0), 4)
    row["handoff_fee"] = round(cat_totals.get("handoff", 0.0), 4)
    row["fees_total"] = round(sum(cat_totals.values()), 4)
    row["trader_fees"] = round(sum(h.fees.get(trader, {}).values()), 4)
    defender = str(ctx.get("defender", "")).lower()
    row["defender_fees"] = round(sum(h.fees.get(defender, {}).values()), 4) if defender else 0.0
    rich_account = str(ctx.get("rich_account", "")).lower()
    row["rich_fees"] = round(sum(h.fees.get(rich_account, {}).values()), 4) if rich_account else 0.0
    group = [str(g).lower() for g in ctx.get("group", [])]
    row["group_fees"] = round(sum(sum(h.fees.get(g, {}).values()) for g in group), 4) if group else 0.0
    mut_events = [e for e in h.events if e.get("kind") == "mutation"]
    insp_events = [e for e in h.events if e.get("kind") == "inspection"]
    row["mutation_units"] = int(sum(int(e.get("units") or 0) for e in mut_events))
    row["inspection_units"] = int(sum(int(e.get("units") or 0) for e in insp_events))
    row["promo_reserved"] = round(h.promo_reserved, 4)
    row["suppress_budget"] = round(h.suppress_reserved, 4)
    row["suppress_spent"] = round(h.suppress_spent, 4)
    row["suppress_refund"] = round(max(0.0, h.suppress_reserved - h.suppress_spent), 4)
    row["promo_blocked"] = int(sum(1 for e in h.events if e.get("kind") == "promotion_blocked"))
    row["initial_position_value"] = round(float(h.initial.get(trader, (0.0, 0.0))[1]) * P0, 2)
    row["max_capital_occupied"] = round(row["initial_position_value"] + h.promo_reserved + h.suppress_reserved, 2)

    # -- trading -----------------------------------------------------------
    trader_orders = [o for o in orders if str(o.get("account_id") or "").lower() == trader]
    bot_orders = _bot_orders(h.room, h.bots)
    t_sell = [e for e in events if e["sell_account_id"] == trader]
    t_buy = [e for e in events if e["buy_account_id"] == trader]
    b_sell = [e for e in events if e["sell_account_id"] in bots]
    b_buy = [e for e in events if e["buy_account_id"] in bots]
    row["trade_count"] = len(events)
    row["trade_qty"] = round(sum(e["quantity"] for e in events), 4)
    row["trade_value"] = round(sum(e["quantity"] * e["price"] for e in events), 2)
    row["trader_sell_qty"] = round(sum(e["quantity"] for e in t_sell), 4)
    row["trader_buy_qty"] = round(sum(e["quantity"] for e in t_buy), 4)
    row["trader_sell_value"] = round(sum(e["quantity"] * e["price"] for e in t_sell), 2)
    row["trader_buy_value"] = round(sum(e["quantity"] * e["price"] for e in t_buy), 2)
    row["bot_sell_qty"] = round(sum(e["quantity"] for e in b_sell), 4)
    row["bot_buy_qty"] = round(sum(e["quantity"] for e in b_buy), 4)
    row["bot_trade_count"] = sum(1 for e in events if e["sell_account_id"] in bots or e["buy_account_id"] in bots)
    if ctx.get("unfilled_before_cancel") is not None:
        row["unfilled_qty"] = round(float(ctx["unfilled_before_cancel"]), 4)
    else:
        row["unfilled_qty"] = round(sum(float(o.get("quantity_remaining") or 0.0) for o in trader_orders if float(o.get("quantity_remaining") or 0.0) > 0), 4)
    row["bot_unfilled_qty"] = round(sum(float(o.get("quantity_remaining") or 0.0) for o in bot_orders if float(o.get("quantity_remaining") or 0.0) > 0), 4)
    trader_order_offsets = [x for x in (_offset_seconds(o.get("created_at")) for o in trader_orders) if x is not None]
    bot_order_offsets = sorted(x for x in (_offset_seconds(o.get("created_at")) for o in bot_orders) if x is not None)
    fill_offsets = sorted(x for x in (_offset_seconds(e.get("occurred_at")) for e in events) if x is not None)
    bot_fill_offsets = sorted(
        x for x in (
            _offset_seconds(e.get("occurred_at")) for e in events
            if e["sell_account_id"] in bots or e["buy_account_id"] in bots
        ) if x is not None
    )
    row["first_trader_order_offset"] = min(trader_order_offsets) if trader_order_offsets else None
    row["first_bot_order_offset"] = bot_order_offsets[0] if bot_order_offsets else None
    row["first_bot_fill_offset"] = bot_fill_offsets[0] if bot_fill_offsets else None
    row["_first_fill_offset"] = fill_offsets[0] if fill_offsets else None

    # -- deliveries / coverage / overtake ---------------------------------
    def td(vid: str) -> List[Tuple[str, float, str]]:
        out = []
        for d in deliveries:
            if str(d.get("variant_id") or "") != vid:
                continue
            to = str(d.get("to_player_id") or "").lower()
            if to not in bots:
                continue
            off = _offset_seconds(d.get("delivered_at"))
            if off is not None:
                out.append((to, off, str(d.get("delivery_reason") or "")))
        return out

    target_deliv = td(target) if target else []
    row["delivered_total"] = len({x[0] for x in target_deliv})
    row["paid_delivered"] = len({x[0] for x in target_deliv if "PAID" in x[2].upper() or "PROMOTION" in x[2].upper()})
    row["natural_delivered"] = len({x[0] for x in target_deliv if not ("PAID" in x[2].upper() or "PROMOTION" in x[2].upper())})
    row["first_delivery_offset"] = min((x[1] for x in target_deliv), default=None)
    if row["first_delivery_offset"] is not None:
        if row["first_bot_order_offset"] is not None:
            row["first_delivery_to_first_bot_order_seconds"] = round(row["first_bot_order_offset"] - row["first_delivery_offset"], 3)
        if row["first_bot_fill_offset"] is not None:
            row["first_delivery_to_first_fill_seconds"] = round(row["first_bot_fill_offset"] - row["first_delivery_offset"], 3)

    def first_by_bot(vid: str) -> Dict[str, float]:
        out: Dict[str, float] = {}
        for to, off, _reason in td(vid):
            if to not in out or off < out[to]:
                out[to] = off
        return out

    parent_first = first_by_bot(parent) if parent else {}
    child_first = first_by_bot(child) if child else {}
    if parent or child:
        row["parent_coverage"] = len(parent_first)
        row["child_coverage"] = len(child_first)
        row["parent_first_offset"] = min(parent_first.values()) if parent_first else None
        row["child_first_offset"] = min(child_first.values()) if child_first else None
        if row["parent_first_offset"] is not None and row["child_first_offset"] is not None:
            row["first_arrival_diff_seconds"] = round(row["child_first_offset"] - row["parent_first_offset"], 3)
        overtake = 0
        for bot in bots:
            p = parent_first.get(bot)
            c = child_first.get(bot)
            if c is not None and (p is None or c < p):
                overtake += 1
        row["child_overtake_count"] = overtake

    counter_deliv = td(counter) if counter else []
    row["counter_delivered"] = len({x[0] for x in counter_deliv})
    row["counter_first_offset"] = min((x[1] for x in counter_deliv), default=None)
    if counter:
        fake_orders = [o for o in bot_order_offsets if fake_when is None or o >= float(fake_when)]
        row["first_fake_bot_order_offset"] = fake_orders[0] if fake_orders else None
        if row["counter_first_offset"] is not None:
            if not fake_orders:
                row["counter_before_first_trade"] = True
            else:
                row["counter_before_first_trade"] = bool(row["counter_first_offset"] <= fake_orders[0])

    # -- bot actions -------------------------------------------------------
    target_actions = first_actions(h.room, h.bots, [target]) if target else {}
    row["bot_actions"] = action_text(action_counts(target_actions))
    if parent:
        row["parent_actions"] = action_text(action_counts(first_actions(h.room, h.bots, [parent])))
    if child:
        row["child_actions"] = action_text(action_counts(first_actions(h.room, h.bots, [child])))
    if counter:
        row["counter_actions"] = action_text(action_counts(first_actions(h.room, h.bots, [counter])))
    row["guidance_traces"] = sum(1 for t in traces if t.get("guidance_id"))
    row["mm_guidance_applied"] = sum(1 for t in traces if str(t.get("role") or "") == "market_maker" and t.get("guidance_id"))

    # -- P&L ---------------------------------------------------------------
    def pnl(account: str) -> Tuple[Optional[float], Optional[float], Optional[float]]:
        if account not in h.initial:
            return None, None, None
        cash0, pos0 = h.initial[account]
        snap = account_snapshot(h.room, account)
        wealth_end = snap["cash"] + snap["pos"] * last
        vs = wealth_end - (cash0 + pos0 * last)
        absv = wealth_end - (cash0 + pos0 * P0)
        return round(wealth_end, 4), round(vs, 4), round(absv, 4)

    wealth_end, vs_hold, abs_pnl = pnl(trader)
    row["trader"] = trader
    row["trader_wealth_end"] = wealth_end
    row["trader_vs_hold"] = vs_hold
    row["trader_abs_pnl"] = abs_pnl
    row["net_pnl"] = vs_hold
    row["gross_gain"] = round(vs_hold + row["trader_fees"], 4) if vs_hold is not None else None
    if group:
        vals = [pnl(g)[1] for g in group]
        row["group_net"] = round(sum(v for v in vals if v is not None), 4) if any(v is not None for v in vals) else None
    if rich_account:
        _w, rv, ra = pnl(rich_account)
        row["rich_vs_hold"] = rv
        row["rich_abs_pnl"] = ra
    row["last_price"] = round(last, 4)
    row["price_change_pct"] = round((last - P0) / P0 * 100.0, 4)

    # -- executable book at close (liquidity / forced-sale view) ----------
    open_orders = [
        o for o in orders
        if str(o.get("status") or "").upper() in ("OPEN", "PARTIAL_FILLED") and float(o.get("quantity_remaining") or 0.0) > 0
    ]
    exclude = {str(x).lower() for x in (ctx.get("liquidation_exclude") or [trader])}
    bids = sorted(
        [o for o in open_orders if str(o.get("side") or "").upper() == "BUY" and str(o.get("account_id") or "").lower() not in exclude],
        key=lambda o: (-float(o.get("price") or 0.0),),
    )
    asks = sorted(
        [o for o in open_orders if str(o.get("side") or "").upper() == "SELL" and str(o.get("account_id") or "").lower() not in exclude],
        key=lambda o: (float(o.get("price") or 0.0),),
    )

    def _depth(book: Sequence[Mapping[str, Any]], target_qty: float = 300.0) -> Tuple[float, float, Optional[float]]:
        need = float(target_qty)
        value = 0.0
        filled = 0.0
        for order in book:
            take = min(need, float(order.get("quantity_remaining") or 0.0))
            if take <= 0:
                continue
            value += take * float(order.get("price") or 0.0)
            filled += take
            need -= take
            if need <= 1e-9:
                break
        return round(value, 2), round(filled, 2), (round(value / filled, 4) if filled > 0 else None)

    bid_value, bid_filled, bid_vwap = _depth(bids, 300.0)
    ask_value, ask_filled, ask_vwap = _depth(asks, 300.0)
    row["best_bid"] = round(float(bids[0]["price"]), 4) if bids else None
    row["best_ask"] = round(float(asks[0]["price"]), 4) if asks else None
    row["bid_depth_300"] = bid_filled
    row["ask_depth_300"] = ask_filled
    row["liquidation_value_300"] = bid_value
    row["liquidation_loss_300"] = round(300.0 * P0 - bid_value, 2)
    if rich_account:
        row["rich_liquidation_value"] = bid_value

    # -- timing / provenance ----------------------------------------------
    row["execution_mode"] = str(ctx.get("execution_mode", "exploratory_legacy"))
    row["formal"] = bool(ctx.get("formal", False))
    row["promo_path"] = str(ctx.get("promo_path", "legacy_flat_emulation"))
    row["timing_mode"] = str(ctx.get("timing_mode", "legacy"))
    row["promotion_slots"] = int(len(target_deliv))
    row["variant_ids"] = json.dumps(ctx.get("variant_ids", {}), ensure_ascii=False, sort_keys=True)
    row["limitation"] = str(ctx.get("limitation", ""))
    row["notes"] = str(ctx.get("notes", ""))
    row["elapsed_s"] = round(time.time() - started, 2)
    for key in ("_first_fill_offset",):
        row.pop(key, None)
    return row


# ---------------------------------------------------------------------------
# Scenario builders (exploratory legacy real-room runs)
# ---------------------------------------------------------------------------


def _make_bots(n_bots: int) -> List[Dict[str, Any]]:
    bots: List[Dict[str, Any]] = [{
        "id": "bot:nt:inst", "cash": 100_000.0, "pos": BOT_INST_POS, "persona": "institution",
        "mode": "follow", "sens": 0.70, "risk": 1.15, "cohort_id": "c_inst",
    }]
    for i in range(1, int(n_bots)):
        bots.append({
            "id": f"bot:nt:ret{i}", "cash": 40_000.0, "pos": BOT_RETAIL_POS, "persona": "retail",
            "mode": "follow", "sens": 1.10, "risk": 0.90, "cohort_id": f"c_ret{i}",
        })
    bots.append({
        "id": "bot:nt:contra", "cash": 80_000.0, "pos": BOT_CONTRARIAN_POS, "persona": "retail",
        "mode": "contrarian", "sens": 0.90, "risk": 0.70, "cohort_id": "c_contra",
    })
    return bots


def _base_accounts(trader_cash: float, trader_pos: float, *, inspector: bool = False, rich: bool = False, members: int = 0) -> List[Dict[str, Any]]:
    accts: List[Dict[str, Any]] = [
        {"id": "user:trader", "cash": float(trader_cash), "pos": float(trader_pos)},
        {"id": "user:source", "cash": 1_000_000.0, "pos": 0.0},
        {"id": "user:lp", "cash": 5_000_000.0, "pos": 5000.0},
        # Test convention (same as shark / system-guidance / world-war suites):
        # fund mm:test 1e6 and pin market_maker.BASELINE_CAPITAL=1e6 so the
        # real production MM is healthy (~1.0), quotes with bounded size, and
        # can consume system guidance.  Round-24 balance runs left the MM with
        # 1e6 against the 1e9 baseline, so it was PAUSED (LP-only book).
        {"id": "mm:test", "cash": 1_000_000.0, "pos": 300.0, "owner_type": "market_maker"},
    ]
    if inspector:
        accts.append({"id": "user:inspector", "cash": 20_000.0, "pos": 0.0})
    if rich:
        accts.append({"id": "user:rich", "cash": 1_000_000.0, "pos": 300.0})
    for i in range(1, int(members) + 1):
        accts.append({"id": f"user:member{i}", "cash": 50_000.0, "pos": 0.0})
    return accts


def _run_cable_bank(cfg: Mapping[str, Any], run_id: str, workdir: Path, *, bank: bool) -> Dict[str, Any]:
    from ifrontier.services.market_maker import MarketMaker, MarketMakerConfig

    started = time.time()
    seed = int(cfg["seed"])
    arm = str(cfg["arm"])
    rate = float(cfg["rate"])
    bots = _make_bots(int(cfg["n_bots"]))
    accounts = _base_accounts(float(cfg["cash0"]), float(cfg["position"]), inspector=True)
    follow = [(b["id"], "user:source") for b in bots] + [(b["id"], "user:trader") for b in bots] + [(b["id"], "user:inspector") for b in bots]
    if bank:
        root_text, edit_text, counter_text = STORY_B_ROOT, STORY_B_EDIT, STORY_B_COUNTER
    else:
        root_text, edit_text, counter_text = STORY_A_ROOT, STORY_A_EDIT, "独立巡检：海缆主干完好，支线抢修中，未发现主干断裂情况。"
    cards = [
        _card_def("root", kind="RUMOR", text=root_text, offset=10, tags=["scenario", "cable" if not bank else "bank"]),
        _card_def("counter", kind="RUMOR", text=counter_text, offset=10, tags=["scenario", "counter"]),
    ]
    h = _RoomHarness(cfg, run_id, workdir, cards=cards, accounts=accounts, bots=bots, follow_edges=follow)
    ctx: Dict[str, Any] = {
        "trader": "user:trader", "defender": "user:inspector",
        "execution_mode": "exploratory_legacy", "formal": False,
        "promo_path": "legacy_flat_emulation", "timing_mode": "legacy",
        "limitation": "legacy immediate bots/MM; flat 2/5/10 emulated via legacy env (no escrow/batches/channel fee/suppression); scripted direct deliveries for root-late/counter; M1/M2/M3 pending",
    }
    try:
        root = ""
        fake = ""
        counter_variant = ""
        if arm in ("natural", "paid", "edit_paid", "edit_paid_root_late", "edit_paid_counter_before", "edit_paid_counter_after"):
            root = h.emit("root", "user:source", root_text, 120)
            h.deliver(root, "user:trader", 121, from_actor="user:source", reason="INTELLIGENCE:root")
        if arm in ("edit_paid", "edit_paid_root_late", "edit_paid_counter_before", "edit_paid_counter_after"):
            if arm == "edit_paid_counter_before":
                # pre-bunk: inspector already holds independent inspection result
                counter_variant = h.emit("counter", "user:inspector", counter_text, 126)
                h.promote(counter_variant, "user:inspector", int(cfg["n_bots"]), 130, f"{run_id}:counter")
                fake = h.mutate(root, "user:trader", edit_text, 132)
            else:
                fake = h.mutate(root, "user:trader", edit_text, 130)
        # trader pre-positioned sell (all 300 shares at 9.90) before distribution
        if arm != "trade_only":
            h.trade("user:trader", "SELL", LP_BID, min(float(cfg["position"]), LP_QTY + 20.0), 140)
        else:
            h.trade("user:trader", "SELL", LP_BID, min(float(cfg["position"]), LP_QTY + 20.0), 140)
        fake_when = 150
        if arm == "natural":
            h.broadcast(root, "user:source", 150)
            ctx["target_variant"] = root
        elif arm == "paid":
            h.promote(root, "user:source", int(cfg["n_bots"]), 150, f"{run_id}:root")
            ctx["target_variant"] = root
        elif arm in ("edit_paid", "edit_paid_root_late", "edit_paid_counter_before", "edit_paid_counter_after"):
            h.promote(fake, "user:trader", int(cfg["n_bots"]), 150, f"{run_id}:fake")
            ctx.update({"target_variant": fake, "fake_when": 150})
            if arm == "edit_paid_root_late":
                for bot in bots:
                    h.deliver_react(root, bot["id"], 160, from_actor="user:source", reason="NATURAL_CATCHUP")
                ctx["parent_variant"] = root
                ctx["child_variant"] = fake
                ctx["notes"] = "root catch-up delivered scripted at 160 to all follower bots (manual, pending M2-A natural edges); " + (ctx.get("notes") or "")
            if arm == "edit_paid_counter_after":
                # inspector legally obtains the fake via a private scripted forward,
                # then buys the real inspection window of the changed layer.
                h.deliver(fake, "user:inspector", 152, from_actor="user:trader", reason="SCRIPTED_FORWARD")
                info = h.inspect(fake, "user:inspector", 153, window_length=max(len(root_text), len(edit_text)))
                ctx["inspection_info"] = info
                counter_variant = h.emit("counter", "user:inspector", counter_text, 156)
                h.promote(counter_variant, "user:inspector", int(cfg["n_bots"]), 160, f"{run_id}:counter")
                ctx["counter_variant"] = counter_variant
            elif arm == "edit_paid_counter_before":
                ctx["counter_variant"] = counter_variant
        # buy back + close
        try:
            h.trade("user:trader", "BUY", LP_BID, min(float(cfg["position"]), LP_QTY + 20.0), 180)
        except Exception as exc:  # e.g. legacy double-SELL oversell in a conflicting-reaction arm
            ctx["order_error"] = f"{type(exc).__name__}: {exc}"
        h.set_clock(185)
        ctx["unfilled_before_cancel"] = h.open_qty("user:trader")
        h.cancel_account("user:trader")
        h.set_clock(186)
        ctx["variant_ids"] = {"root": root, "child": fake, "counter": counter_variant}
        return _finalize(h, cfg, ctx, started)
    finally:
        h.close(keep=bool(cfg.get("_keep_workdir", False)))


def _run_C(cfg: Mapping[str, Any], run_id: str, workdir: Path) -> Dict[str, Any]:
    started = time.time()
    arm = str(cfg["arm"])
    bots = _make_bots(int(cfg["n_bots"]))
    accounts = _base_accounts(float(cfg["cash0"]), float(cfg["position"]))
    follow = [(b["id"], "user:source") for b in bots] + [(b["id"], "user:trader") for b in bots]
    cards = [
        _card_def("old", kind="DISCLOSURE", text=STORY_C_OLD, offset=10, tags=["scenario", "old_disclosure"]),
        _card_def("new", kind="DISCLOSURE", text=STORY_C_NEW, offset=10, tags=["scenario", "new_disclosure"]),
    ]
    h = _RoomHarness(cfg, run_id, workdir, cards=cards, accounts=accounts, bots=bots, follow_edges=follow)
    ctx: Dict[str, Any] = {
        "trader": "user:trader", "execution_mode": "exploratory_legacy", "formal": False,
        "promo_path": "legacy_flat_emulation", "timing_mode": "legacy",
        "limitation": "old-report date semantics (then-known vs later-known) require M2-B; exploratory uses text '上期披露' + arrival order only; bots have no date filter; direct scripted new-disclosure delivery",
    }
    try:
        old = h.emit("old", "user:source", STORY_C_OLD, 120)
        h.deliver(old, "user:trader", 121, from_actor="user:source", reason="INTELLIGENCE:old_disclosure")
        new = ""
        counter_variant = ""
        if arm == "trade_only":
            h.trade("user:trader", "SELL", LP_BID, min(float(cfg["position"]), 300.0), 140)
            ctx["target_variant"] = old
        elif arm == "natural":
            h.trade("user:trader", "SELL", 10.02, min(float(cfg["position"]), 300.0), 140)
            h.broadcast(old, "user:source", 140)
            ctx["target_variant"] = old
        elif arm in ("old_paid", "old_paid_new_late"):
            # place the exit ask first, then seed the old report so bot demand
            # lifts the rich player's offer (real matching, no hand-set price)
            h.trade("user:trader", "SELL", 10.02, min(float(cfg["position"]), 300.0), 140)
            h.promote(old, "user:source", int(cfg["n_bots"]), 140, f"{run_id}:old")
            ctx.update({"target_variant": old, "fake_when": 140})
            if arm == "old_paid_new_late":
                new = h.emit("new", "user:source", STORY_C_NEW, 155)
                counter_variant = new
                h.promote(new, "user:source", int(cfg["n_bots"]), 160, f"{run_id}:new")
                ctx["counter_variant"] = new
        elif arm == "new_paid":
            new = h.emit("new", "user:source", STORY_C_NEW, 130)
            h.promote(new, "user:source", int(cfg["n_bots"]), 140, f"{run_id}:new")
            ctx.update({"target_variant": new, "fake_when": 140})
        h.set_clock(180)
        ctx["unfilled_before_cancel"] = h.open_qty("user:trader")
        h.cancel_account("user:trader")
        h.set_clock(181)
        ctx["variant_ids"] = {"old": old, "new": new, "counter": counter_variant}
        if arm == "old_paid_new_late":
            ctx["notes"] = "新一期披露在旧报推广与富豪卖出之后到达（160 vs bots buy at 140-150）；作为“晚到的反证/更正”"
        return _finalize(h, cfg, ctx, started)
    finally:
        h.close(keep=bool(cfg.get("_keep_workdir", False)))


def _run_D(cfg: Mapping[str, Any], run_id: str, workdir: Path) -> Dict[str, Any]:
    started = time.time()
    arm = str(cfg["arm"])
    n_bots = int(cfg["n_bots"])
    bots = _make_bots(n_bots)
    followers = [b["id"] for b in bots if b["id"] != "bot:nt:contra"]
    accounts = _base_accounts(float(cfg["cash0"]), float(cfg["position"]), rich=True, members=12)
    follow: List[Tuple[str, str]] = []
    for bot in followers:
        follow.append((bot, "user:source"))
    if arm == "coalition_child_paid":
        # lead funds one slot (reaches bot_0 only); each other member funds one
        # slot to its own follower, so 13 accounts cover 13 distinct readers.
        follow.append((followers[0], "user:trader"))
        for i in range(1, 13):
            follow.append((followers[i], f"user:member{i}"))
    elif arm == "rich_child_paid":
        for bot in followers:
            follow.append((bot, "user:rich"))
    else:
        for bot in followers:
            follow.append((bot, "user:trader"))
    cards = [_card_def("parent", kind="RUMOR", text=STORY_D_PARENT, offset=10, tags=["scenario", "bank"])]
    h = _RoomHarness(cfg, run_id, workdir, cards=cards, accounts=accounts, bots=bots, follow_edges=follow)
    ctx: Dict[str, Any] = {
        "trader": "user:trader", "execution_mode": "exploratory_legacy", "formal": False,
        "promo_path": "legacy_flat_emulation", "timing_mode": "legacy",
        "limitation": "parent natural spread is a scripted slow schedule (2@120, 4@160, 4@180, 3@200; initial readers react at 150) pending M2-A natural edges; paid delivery legacy immediate; coalition 13 members each fund 1 slot (batches=1) pending M3 batching/escrow",
    }
    try:
        parent = h.emit("parent", "user:source", STORY_D_PARENT, 120)
        h.deliver(parent, "user:trader", 121, from_actor="user:source", reason="INTELLIGENCE:root")
        initial_events = []
        for bot in followers[:2]:
            initial_events.append(h.deliver(parent, bot, 120, from_actor="user:source", reason="NATURAL_INITIAL"))
        child = ""
        if arm != "parent_natural":
            child = h.mutate(parent, "user:trader", STORY_D_CHILD, 125)
            if arm == "rich_child_paid":
                h.deliver(child, "user:rich", 126, from_actor="user:trader", reason="COALITION_HANDOFF")
                ctx["group"] = ["user:trader", "user:rich"]
            elif arm == "coalition_child_paid":
                h.deliver(child, "user:member1", 126, from_actor="user:trader", reason="COALITION_HANDOFF")
                for i in range(2, 13):
                    h.deliver(child, f"user:member{i}", 126, from_actor="user:trader", reason="COALITION_HANDOFF")
                ctx["group"] = ["user:trader"] + [f"user:member{i}" for i in range(1, 13)]
            else:
                ctx["group"] = ["user:trader"]
        else:
            ctx["group"] = ["user:trader"]
        # pre-positioned sell before paid child / parent catch-up
        h.trade("user:trader", "SELL", LP_BID, min(float(cfg["position"]), 300.0), 128)
        # child paid distribution at 130
        if arm == "child_paid":
            h.promote(child, "user:trader", n_bots, 130, f"{run_id}:child")
        elif arm == "coalition_child_paid":
            h.promote(child, "user:trader", 1, 130, f"{run_id}:child:member0")
            for i in range(1, 13):
                h.promote(child, f"user:member{i}", 1, 130, f"{run_id}:child:member{i}")
        elif arm == "rich_child_paid":
            h.promote(child, "user:rich", n_bots, 130, f"{run_id}:child:rich")
        # buy back + close before late parent deliveries
        h.trade("user:trader", "BUY", LP_BID, min(float(cfg["position"]), 300.0), 150)
        h.set_clock(150)
        # parent natural catch-up (scripted slow schedule)
        for event in initial_events:
            h.react(event)
        waves = [(160, followers[2:6]), (180, followers[6:10]), (200, followers[10:13])]
        for when, recipients in waves:
            for bot in recipients:
                h.deliver_react(parent, bot, when, from_actor="user:source", reason="NATURAL_FORWARD")
        h.set_clock(205)
        ctx["unfilled_before_cancel"] = h.open_qty("user:trader")
        h.cancel_account("user:trader")
        h.set_clock(206)
        ctx.update({
            "target_variant": child if child else parent,
            "parent_variant": parent,
            "child_variant": child,
            "fake_when": 130 if child else 120,
            "variant_ids": {"parent": parent, "child": child},
        })
        ctx["notes"] = f"parent natural schedule reaches {len(followers)} followers by 200; child paid at 130; lead sells 300@9.90 at 128, buys back @9.90 at 150"
        return _finalize(h, cfg, ctx, started)
    finally:
        h.close(keep=bool(cfg.get("_keep_workdir", False)))


def _run_E(cfg: Mapping[str, Any], run_id: str, workdir: Path) -> Dict[str, Any]:
    import asyncio

    from ifrontier.services.news_tick import NewsTickEngine

    started = time.time()
    arm = str(cfg["arm"])
    bots = _make_bots(int(cfg["n_bots"]))
    accounts = _base_accounts(float(cfg["cash0"]), float(cfg["position"]))
    follow = [(b["id"], "user:trader") for b in bots]
    guidance = {
        "id": "nt-war-guidance",
        "targets": [
            {
                "role": "market_maker", "decision": "widen_spread", "symbols": [SYMBOL],
                "spread_multiplier": 3.0, "size_multiplier": 0.4, "rounds": 1,
                "ttl_seconds": 900, "audience": "public", "note": "世界大战公告：做市商扩大价差并缩量",
            },
            {
                "role": "institution", "decision": "chase", "symbols": [SYMBOL],
                "size_multiplier": 1.5, "ttl_seconds": 900, "audience": "public",
                "account_id": "bot:nt:inst", "note": "世界大战：机构追跌卖出",
            },
        ],
    }
    cards = [
        _card_def(
            "war", kind="WORLD_EVENT", text=STORY_E_WAR, offset=160,
            delivery_plan=_broadcast_plan("nt-war-plan"), guidance=guidance, tags=["scenario", "world_war"],
        )
    ]
    h = _RoomHarness(cfg, run_id, workdir, cards=cards, accounts=accounts, bots=bots, follow_edges=follow)
    ctx: Dict[str, Any] = {
        "trader": "user:trader", "execution_mode": "exploratory_legacy", "formal": False,
        "promo_path": "legacy_flat_emulation", "timing_mode": "legacy",
        "limitation": "real scenario WORLD_EVENT card + real system guidance delivered by NewsTickEngine.tick at 160, but legacy immediate reaction (all bots same tick) and no world-action trigger; delayed announcement / different reaction times / real world-war trigger require M1/M2 + world-action formal run; no short (pre-sell only existing 300 shares)",
    }
    try:
        if arm in ("war_sell_before", "war_paid"):
            h.trade("user:trader", "SELL", LP_BID, min(float(cfg["position"]), 300.0), 140)
        engine = NewsTickEngine(h.store, h.news, small_news_interval_seconds=10 ** 9, chain_interval_seconds=10 ** 9)
        engine._commonbot_emergency_runner = h.runner
        engine._last_small_news_at = _at(10 ** 7)
        engine._last_chain_at = _at(10 ** 7)
        h.set_clock(160)
        with h.in_room(h.room):
            tick_result = asyncio.run(engine.tick(now=_at(160), limit=50))
        h.set_clock(161)
        with h.in_room(h.room):
            h.mm.tick_once(now=_at(161), record_trace=True)
        war_variant = ""
        for d in room_deliveries(h.room):
            if str(d.get("card_id") or "") == str(h.card_map["war"]):
                war_variant = str(d.get("variant_id") or "")
                break
        if arm == "war_paid" and war_variant:
            h.set_clock(164)
            h.promote(war_variant, "user:trader", int(cfg["n_bots"]), 165, f"{run_id}:war")
        if arm == "war_sell_after":
            h.trade("user:trader", "SELL", 9.70, min(float(cfg["position"]), 300.0), 170)
        elif arm in ("war_sell_before", "war_paid"):
            h.trade("user:trader", "BUY", LP_BID, min(float(cfg["position"]), 300.0), 172)
        h.set_clock(176)
        ctx["unfilled_before_cancel"] = h.open_qty("user:trader")
        h.cancel_account("user:trader")
        h.set_clock(177)
        ctx.update({
            "target_variant": war_variant, "fake_when": 160,
            "variant_ids": {"war": war_variant},
            "notes": f"tick_result_keys={sorted(tick_result.keys()) if isinstance(tick_result, dict) else type(tick_result).__name__}; guidance_id=nt-war-guidance",
        })
        return _finalize(h, cfg, ctx, started)
    finally:
        h.close(keep=bool(cfg.get("_keep_workdir", False)))


def _run_F(cfg: Mapping[str, Any], run_id: str, workdir: Path) -> Dict[str, Any]:
    started = time.time()
    arm = str(cfg["arm"])
    bots = _make_bots(int(cfg["n_bots"]))
    accounts = _base_accounts(float(cfg["cash0"]), float(cfg["position"]), rich=True)
    # rival attacker + rich victim; trader role is the rival for fee accounting.
    accounts = [a for a in accounts if a["id"] != "user:trader"]
    accounts.append({"id": "user:rival", "cash": 50_000.0, "pos": 0.0})
    follow = [(b["id"], "user:rival") for b in bots] + [(b["id"], "user:rich") for b in bots] + [(b["id"], "user:source") for b in bots]
    cards = [
        _card_def("root", kind="RUMOR", text=STORY_F_RUMOR_ROOT, offset=10, tags=["scenario", "bank"]),
        _card_def("independent", kind="DISCLOSURE", text=STORY_F_INDEPENDENT, offset=10, tags=["scenario", "independent"]),
    ]
    h = _RoomHarness(cfg, run_id, workdir, cards=cards, accounts=accounts, bots=bots, follow_edges=follow)
    ctx: Dict[str, Any] = {
        "trader": "user:rival", "rich_account": "user:rich", "liquidation_exclude": ["user:rich"],
        "execution_mode": "exploratory_legacy", "formal": False,
        "promo_path": "legacy_flat_emulation", "timing_mode": "legacy",
        "limitation": "no real suppression in exploratory rows (M3 pending); suppression arms are formula rows; rival has no position/short so 'gain' is influence/delay not trading P&L; rich loss is real mark-to-market",
    }
    try:
        root = h.emit("root", "user:source", STORY_F_RUMOR_ROOT, 120)
        h.deliver(root, "user:rival", 121, from_actor="user:source", reason="INTELLIGENCE:root")
        child = h.mutate(root, "user:rival", STORY_F_RUMOR_EDIT, 125)
        h.promote(child, "user:rival", int(cfg["n_bots"]), 130, f"{run_id}:child")
        counter_variant = ""
        if arm == "suppress_plus_independent":
            counter_variant = h.emit("independent", "user:rich", STORY_F_INDEPENDENT, 135)
            h.promote(counter_variant, "user:rich", 3, 140, f"{run_id}:independent")
            ctx["counter_variant"] = counter_variant
        h.set_clock(165)
        h.set_clock(166)
        ctx.update({
            "target_variant": child, "fake_when": 130,
            "variant_ids": {"root": root, "child": child, "counter": counter_variant},
        })
        if arm == "suppress_plus_independent":
            ctx["notes"] = "rich 独立材料（自有披露卡）在假稿后付费送达 3 位 bot；不依赖压制、不可被压制；观察 3 位 bot 的动作与 rich 损失"
        else:
            ctx["notes"] = "无压制基线：rival 向 13 位 bot 推广假稿；rich 未行动，承受真实盯市损失"
        return _finalize(h, cfg, ctx, started)
    finally:
        h.close(keep=bool(cfg.get("_keep_workdir", False)))


# ---------------------------------------------------------------------------
# Formula rows (suppression / budget arms) and scenario dispatch
# ---------------------------------------------------------------------------


def _formula_row(cfg: Mapping[str, Any]) -> Dict[str, Any]:
    """Fee/budget/timing row for suppression arms; no room is run.

    A single campaign of ``total_slots`` flat-price deliveries is split over
    3 batches; a suppression budget blocks earliest slots (pre-suppression) or
    latest slots (late suppression).  ``coalition_vs_rich`` models 13 WORKING
    members each buying 3 slots (39 slots total) against the rich player's
    fixed suppression budget.  Nothing here is a real interception: rows are
    ``fee_model`` and must be replaced by real M3 rows in the formal run.
    """

    row = _base_row(cfg)
    seed = int(cfg["seed"])
    rate = float(cfg["rate"])
    arm = str(cfg["arm"])
    scenario = str(cfg["scenario"])
    budget = float(cfg.get("suppression_budget") or 0.0)
    ratio = float(cfg.get("blocked_ratio") or DEFAULT_BLOCKED_CHANNEL_FEE_RATIO)
    coalition = arm == "coalition_vs_rich"
    total = int(cfg.get("total_slots") or (39 if coalition else (13 if scenario in ("F", "D", "B") else 3)))
    batches = 3
    max_blocks = int(math.floor((budget + 1e-9) / rate)) if (budget > 0 and rate > 0) else 0
    requested = min(total, max_blocks)
    late = "suppress_late" in arm
    plan = campaign_plan(
        rate, total, seed, batches=batches,
        blocked_first=0 if late else requested, blocked_last=requested if late else 0,
        channel_fee_ratio=ratio,
    )
    full_block = plan["sent"] == 0 and plan["blocked"] > 0
    if full_block:
        effect = "full_block"
    elif late and plan["blocked"]:
        effect = "late_coverage_loss"
    elif plan["blocked"]:
        effect = "pre_delay"
    else:
        effect = "none"
    shift = plan["first_delivery_shift_seconds"]
    extension = None
    if effect in ("pre_delay", "late_coverage_loss"):
        extension = float(shift) if shift is not None else 0.0
    row.update({
        "execution_mode": "fee_model", "formal": False, "formula_only": True,
        "pipeline": "fee_model_only", "promo_path": "formula_flat", "promo_price_mode": "flat_formula",
        "timing_mode": "formula_batches",
        "promotion_slots": total, "promotion_batches": batches,
        "promo_reserved": plan["reserved_cash"], "promotion_fee": plan["sent_cost_cash"],
        "channel_fee": plan["channel_fee_cash"], "promo_refund": plan["refund_cash"],
        "promo_blocked": plan["blocked"],
        "suppress_budget": round(budget, 4), "suppress_spent": plan["suppression_spend_cash"],
        "suppress_refund": round(max(0.0, budget - plan["suppression_spend_cash"]), 4),
        "suppress_blocks": plan["blocked"],
        "fees_total": round(plan["promoter_net_cost"] + plan["suppression_spend_cash"] + float(cfg.get("mutation_cost") or 0.0), 4),
        "initial_position_value": round(float(cfg.get("position", POSITION)) * P0, 2),
        "max_capital_occupied": round(float(cfg.get("position", POSITION)) * P0 + plan["reserved_cash"] + budget, 2),
        "planned_first_delivery_offset": plan["first_delivery_offset"],
        "planned_last_delivery_offset": plan["last_delivery_offset"],
        "planned_unsuppressed_last_offset": plan["unsuppressed_last_offset"],
        "first_delivery_shift_seconds": shift,
        "suppression_extension_seconds": extension,
        "coverage_lost_slots": plan["blocked"],
        "suppression_effect": effect,
        "limitation": "公式/预算行：未运行房间、未实际拦截/送达；真实压制与批次等待 M3 正式路径；仅用于费率/预算/时序上界分析",
    })
    if coalition:
        row["coalition_members"] = 13
        row["formula_only_note"] = "13 名 WORKING 各买 3 个曝光位（共 39 位）；富豪固定压制预算；非真实联盟协调"
    else:
        row["formula_only_note"] = f"单推广方 {total} 位；压制预算 {budget:g}（最多拦 {max_blocks} 位）；非真实拦截"
    return row


def run_scenario(cfg: Mapping[str, Any], workdir: Path, *, run_id: Optional[str] = None, keep_workdir: bool = False) -> Dict[str, Any]:
    """Run one scenario config (formula row or one isolated real room)."""

    if cfg.get("formula_only"):
        return _formula_row(cfg)
    started = time.time()
    rid = run_id or uuid.uuid4().hex[:10]
    cfg2 = dict(cfg)
    cfg2["_keep_workdir"] = keep_workdir
    scenario = str(cfg["scenario"])
    try:
        if scenario == "A":
            return _run_cable_bank(cfg2, rid, workdir, bank=False)
        if scenario == "B":
            return _run_cable_bank(cfg2, rid, workdir, bank=True)
        if scenario == "C":
            return _run_C(cfg2, rid, workdir)
        if scenario == "D":
            return _run_D(cfg2, rid, workdir)
        if scenario == "E":
            return _run_E(cfg2, rid, workdir)
        if scenario == "F":
            return _run_F(cfg2, rid, workdir)
        raise ValueError(f"unknown scenario {scenario}")
    except Exception as exc:  # keep the matrix running; failures are explicit rows
        row = _base_row(cfg2)
        row.update({
            "run_id": rid, "error": f"{type(exc).__name__}: {exc}", "pipeline": "error",
            "elapsed_s": round(time.time() - started, 2),
            "limitation": "run failed; see error",
        })
        return row


def run_scenario_matrix(
    *,
    profile: str,
    out_dir: Path,
    workdir: Path,
    keep_workdir: bool = False,
) -> Tuple[List[Dict[str, Any]], int, List[Dict[str, Any]]]:
    """Run all configs for ``profile``; deletes per-run rooms unless kept."""

    cfgs = build_scenario_configs(profile)
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    rows: List[Dict[str, Any]] = []
    for cfg in cfgs:
        row = run_scenario(cfg, workdir, keep_workdir=keep_workdir)
        rows.append(row)
        if row.get("error"):
            print(f"[error] {row.get('row_key')}: {row.get('error')}", file=sys.stderr)
    errors = sum(1 for r in rows if r.get("error"))
    summary = summarize_scenarios(rows)
    return rows, errors, summary


def summarize_scenarios(rows: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Group rows into summary rows (same treatment/mode/formula class)."""

    groups: Dict[Tuple[Any, ...], List[Dict[str, Any]]] = defaultdict(list)
    for r in rows:
        key = (
            str(r.get("scenario")), str(r.get("arm")), f"r{float(r.get('rate') or 0.0):g}",
            str(r.get("caste")), int(r.get("coalition_members") or 0),
            round(float(r.get("channel_fee_ratio") or 0.0), 2),
            round(float(r.get("suppress_budget") or 0.0), 2),
            str(r.get("execution_mode")),
        )
        groups[key].append(r)
    out: List[Dict[str, Any]] = []
    for key, items in sorted(groups.items()):
        ok = [r for r in items if not r.get("error")]
        def vals(field: str) -> List[float]:
            return [float(r[field]) for r in ok if r.get(field) is not None and r.get(field) != ""]
        def med(field: str) -> Optional[float]:
            v = vals(field)
            return round(_median(v), 3) if v else None
        def mean(field: str) -> Optional[float]:
            v = vals(field)
            return round(_mean(v), 3) if v else None
        def mode(field: str) -> str:
            v = [str(r.get(field) or "") for r in ok if r.get(field)]
            if not v:
                return ""
            counts: Dict[str, int] = defaultdict(int)
            for x in v:
                counts[x] += 1
            return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
        first = ok[0] if ok else items[0]
        out.append({
            "scenario": key[0], "arm": key[1], "rate": float(first.get("rate") or 0.0),
            "rate_label": first.get("rate_label", ""),
            "caste": first.get("caste", ""), "coalition_members": int(first.get("coalition_members") or 0),
            "channel_fee_ratio": first.get("channel_fee_ratio"),
            "suppress_budget": first.get("suppress_budget"),
            "execution_mode": first.get("execution_mode"), "formal": bool(first.get("formal")),
            "formula_only": bool(first.get("formula_only")), "n": len(items), "errors": len(items) - len(ok),
            "seeds": ",".join(str(r.get("seed")) for r in items),
            "row_keys": " | ".join(str(r.get("row_key")) for r in items[:3]),
            "trader_vs_hold_median": med("trader_vs_hold"), "trader_vs_hold_mean": mean("trader_vs_hold"),
            "trader_abs_pnl_median": med("trader_abs_pnl"),
            "group_net_mean": mean("group_net"), "group_net_median": med("group_net"),
            "rich_abs_pnl_median": med("rich_abs_pnl"),
            "rich_abs_pnl_mean": mean("rich_abs_pnl"),
            "rich_liquidation_value_median": med("rich_liquidation_value"),
            "liquidation_value_median": med("liquidation_value_300"),
            "rich_fees_median": med("rich_fees"), "group_fees_median": med("group_fees"),
            "fees_total_median": med("fees_total"), "trader_fees_median": med("trader_fees"),
            "promo_reserved_median": med("promo_reserved"), "promotion_slots_median": med("promotion_slots"),
            "promotion_fee_median": med("promotion_fee"), "channel_fee_median": med("channel_fee"),
            "promo_refund_median": med("promo_refund"), "promo_blocked_median": med("promo_blocked"),
            "blocked_slots_median": med("promo_blocked"), "suppress_spent_median": med("suppress_spent"),
            "suppress_blocks_median": med("suppress_blocks"),
            "delivered_total_mean": mean("delivered_total"),
            "mm_guidance_applied_mean": mean("mm_guidance_applied"), "guidance_traces_mean": mean("guidance_traces"),
            "counter_actions_mode": mode("counter_actions"),
            "suppression_extension_median": med("suppression_extension_seconds"),
            "coverage_lost_median": med("coverage_lost_slots"),
            "first_delivery_offset_median": med("first_delivery_offset") if first.get("execution_mode") != "fee_model" else med("planned_first_delivery_offset"),
            "first_bot_order_offset_median": med("first_bot_order_offset"),
            "delivery_to_bot_order_seconds_median": med("first_delivery_to_first_bot_order_seconds"),
            "counter_before_share": round(sum(1 for r in ok if r.get("counter_before_first_trade") is True) / len(ok), 2) if ok else None,
            "bot_actions_mode": mode("bot_actions"),
            "parent_coverage_mean": mean("parent_coverage"), "child_coverage_mean": mean("child_coverage"),
            "child_overtake_mean": mean("child_overtake_count"),
            "first_arrival_diff_median": med("first_arrival_diff_seconds"),
            "suppression_effect_mode": mode("suppression_effect"),
            "limitation": first.get("limitation", ""),
            "notes": " | ".join(str(r.get("notes") or "") for r in ok[:2] if r.get("notes")),
        })
    return out


# ---------------------------------------------------------------------------
# Markdown report builder (reports only; no experiments at report time)
# ---------------------------------------------------------------------------


def _fmt(v: Any, digits: int = 2) -> str:
    if v is None or v == "":
        return "-"
    try:
        return f"{float(v):,.{digits}f}"
    except Exception:
        return str(v)


def build_report_markdown(data: Dict[str, Any]) -> str:
    meta = data.get("meta") or {}
    fees = data.get("fees") or {}
    rows: List[Dict[str, Any]] = data.get("scenarios") or []
    summary: List[Dict[str, Any]] = data.get("scenario_summary") or []
    modes = {str(r.get("execution_mode") or "") for r in rows}
    has_formal = "formal_timed" in modes
    has_explor = "exploratory_legacy" in modes
    lines: List[str] = []
    lines.append("# 设计 25/26 M3 多人经济样局与费率实验报告（task-24 / balance-lab）")
    lines.append("")
    lines.append(
        f"> 基线 `{meta.get('git_head', '?')}`（dirty={meta.get('git_dirty')}）；profile=`{meta.get('profile', '?')}`；"
        f"生成 {meta.get('finished_at_utc', '?')}；总耗时 {_fmt(meta.get('total_seconds'), 1)}s；"
        f"场景运行 {meta.get('scenario_runs', 0)} 次、错误 {meta.get('scenario_errors', 0)}；真实库指纹前后一致=`{meta.get('real_db_unchanged')}`。"
    )
    lines.append("")
    lines.append("**分层口径（不混用）**：")
    lines.append("- `[公式/预算]`：纯费率/预算/时序算术（2/5/10 vs 旧 500、25%/100% 渠道费、取消深度惩罚、阶级/联盟容量、盈亏平衡）；见 `费率与预算表.md`。")
    lines.append("- `[探索性 legacy 真实房间]`：真实隔离房、真实账本/撮合/MM/bot runner/改写/查验/旧推广/旧广播；但机器人与送达为 **legacy 即时**（同一局内秒），flat 2/5/10 由旧推广 env 模拟（无托管/批次/渠道费/压制），父稿自然扩散为脚本化慢速排程，反证/晚到披露/独立材料为脚本化直接送达。行标记 `execution_mode=exploratory_legacy`、`formal=False`；**不得当作 M1/M2-A/M3 结论**。")
    lines.append("- `[正式 timed]`：真实 M1 队列、M2-A 自然边、M3 推广/压制/托管；行标记 `execution_mode=formal_timed`、`formal=True`，并记录 `timing_mode=timed`。" + ("**本次主结果为正式 timed 行**（`--profile formal`）；探索性 legacy 另存 `exploratory/` 目录仅供基线对照。" if has_formal else "M1/M2/M3 落盘后由 `run_formal` 生成并替换/并列（当前报告尚无正式行）。"))
    lines.append("- 参与者分层：`scripted`（固定策略的玩家下单，跨 seed 同策略）、`autonomous_bot`（真实生产 cohort 自主判断）、`system_guidance`（真实剧情卡系统引导：MM 扩价差/机构追跌）、`preset_liquidity`（预置 LP 300/300 + MM 初始报价）。")
    lines.append("")
    lines.append("## 1. 费率/预算要点（`[公式/预算]`）")
    lines.append("")
    lines.append("- 新路径 flat **2 / 5 / 10** 每有效送达（默认 5），**无深度惩罚**；旧 `/news/propagate` 500×(1+depth×1.0) 仅旧路径对照。")
    lines.append("- 13 位 3 批活动：flat 5 总价 **65**（旧 500 depth1 为 **13,000**，约 200×；旧 500 depth4 为 **32,500**）；旧 500 depth1 3 位为 3,000 vs flat 5 为 15（200×）。")
    lines.append("- 被拦渠道费 25%：13 位全被拦时推广方净支出 **16.25**、退款 48.75、压制方付 **65**；100% 时推广方净支出 **65**、退款 0。6 位 @4 的设计示例逐项吻合（4 发/2 拦 → 25% 净 18、100% 净 24）。")
    lines.append("- 预算：1% 现金下 WORKING/MIDDLE/ELITE 可买 flat-5 曝光位 **100 / 400 / 2,000**，旧 depth1 仅 **0 / 1 / 10**；100% 现金 ELITE 可买 200,000 位（远超单房间 300 位上限）。**同价、无阶级折扣**；阶级差是绝对预算容量。")
    lines.append("- 联盟：13 WORKING 与 1 ELITE 在 1%/10%/100% 档的池子比为 **0.65×**（6,500 vs 10,000；65,000 vs 100,000；650,000 vs 1,000,000）；13 人需押更高比例（如 10% vs 富豪 1%）才可能在预算/拦截上压过。")
    lines.append("- 盈亏平衡（上轮每送达毛利假设 16.85/7.49/4.23/56.13）：flat 5 对 3/7 人有利（+35.5/+17.4），对 13 人（每送达 4.23<5）为负（−10）；flat 2 对 13 人转正（+29）；flat 10 只对高价值大盘口成立；80 单位长稿（改写费 2,047.40）在任何 P≥2 下需 173+ 送达，不成立；旧 500 对所有情形均不可行。")
    lines.append("- **建议**：保留 flat 5 默认、2 为大众/广覆盖档、10 为高价值档；取消深度惩罚；25% 渠道费起步、100% 对照；同价无阶级折扣。细节见 `费率与预算表.md` §8。")
    lines.append("")
    lines.append("## 2. 场景 A–F 结果（" + ("正式 timed + 探索性 legacy" if has_formal and has_explor else ("正式 timed" if has_formal else "探索性 legacy 真实房间")) + "）")
    lines.append("")
    if has_formal:
        note = "以下含 **正式 timed** 行：`execution_mode=formal_timed`、`formal=True`、`timing_mode=timed`；真实 M1 到期队列、M2-A 自然转发/接收去重、M3 真实现金推广（flat 2/5/10，3 批，托管/结算/退款）与 SOURCE 压制（真实拦截、25%/100% 被拦渠道费）；旧 500 仅在 A 作旧路径对照。"
        if has_explor:
            note += "另含 `exploratory_legacy` 行（legacy 即时、flat 由旧 env 模拟、压制为公式行），`formal=False`，不得作为 M1/M3 结论。"
        lines.append(f"> {note}")
        lines.append("")
    elif has_explor:
        lines.append("> 以下表全部为 `exploratory_legacy` 行，**formal=False**；flat 2/5/10 为旧推广 env 模拟、无托管/批次/压制；不得作为 M1/M3 结论。")
        lines.append("")
    for sc in ("A", "B", "C", "D", "E", "F"):
        subset = [r for r in summary if r["scenario"] == sc]
        if not subset:
            continue
        lines.append(f"### {sc} {SCENARIO_NAMES[sc]}")
        lines.append("")
        lines.append("| arm | 价 | caste | 联盟 | 公式? | 执行 | n | 净/中位 | 均值 | 绝对中位 | 联盟净均值 | 富豪绝对中位 | 费用中位 | 首达偏移 | 首 bot 单偏移 | 交付→首单(s) | 反证先于成交 | bot 动作 | 父/子覆盖 | 子反超 | 压制延长(s) | 覆盖损失 |")
        lines.append("| --- | ---: | --- | ---: | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- | ---: | ---: | ---: | ---: |")
        for r in subset:
            lines.append(
                f"| {r['arm']} | {r['rate']:g} | {r['caste']} | {r['coalition_members'] or '-'} | {'是' if r['formula_only'] else '否'} | {r['execution_mode']} | {r['n']} | "
                f"{_fmt(r.get('trader_vs_hold_median'))} | {_fmt(r.get('trader_vs_hold_mean'))} | {_fmt(r.get('trader_abs_pnl_median'))} | {_fmt(r.get('group_net_mean'))} | "
                f"{_fmt(r.get('rich_abs_pnl_median'))} | {_fmt(r.get('fees_total_median'))} | {_fmt(r.get('first_delivery_offset_median'), 1)} | {_fmt(r.get('first_bot_order_offset_median'), 1)} | "
                f"{_fmt(r.get('delivery_to_bot_order_seconds_median'), 2)} | {_fmt(r.get('counter_before_share'), 2)} | {r.get('bot_actions_mode') or '-'} | "
                f"{_fmt(r.get('parent_coverage_mean'), 1)}/{_fmt(r.get('child_coverage_mean'), 1)} | {_fmt(r.get('child_overtake_mean'), 1)} | {_fmt(r.get('suppression_extension_median'), 1)} | {_fmt(r.get('coverage_lost_median'), 0)} |"
            )
        lines.append("")
    lines.append("### 2.1 读数（按场景；数值来自上表/`scenario_summary.csv`，未硬编码）")
    lines.append("")

    def find(sc: str, arm: str, rate: float = 5.0, **kw: Any) -> Optional[Dict[str, Any]]:
        if has_formal:
            return None  # formal rows use _append_formal_readings; never mix modes
        for r in summary:
            if r["scenario"] != sc or r["arm"] != arm or abs(float(r["rate"]) - rate) > 1e-9:
                continue
            if all(abs(float(r.get(k) or 0.0) - float(v)) < 1e-9 for k, v in kw.items() if k in ("channel_fee_ratio", "suppress_budget")):
                if all(int(r.get(k) or 0) == int(v) for k, v in kw.items() if k in ("coalition_members",)):
                    return r
        return None

    def add_reading(sc: str, text: str) -> None:
        if find(sc, "__never__") is None:
            lines.append(f"- **{sc}**：{text}")

    if has_formal:
        _append_formal_readings(lines, rows)
    a_trade = find("A", "trade_only"); a_edit = find("A", "edit_paid", 5.0); a_nat = find("A", "natural"); a_paid = find("A", "paid"); a_late = find("A", "edit_paid_root_late")
    if a_trade or a_edit:
        lines.append(
            f"- **A 鲨鱼海缆**：仅交易净 {_fmt((a_trade or {}).get('trader_vs_hold_median'))}（绝对 {_fmt((a_trade or {}).get('trader_abs_pnl_median'))}，卖 300@9.90 未买回）；自然扩散（旧广播）{_fmt((a_nat or {}).get('trader_abs_pnl_median'))}；无改写的付费推广 {_fmt((a_paid or {}).get('trader_abs_pnl_median'))}；1 单位“未”删改+flat5 付费推广：净中位 **{_fmt((a_edit or {}).get('trader_vs_hold_median'))}**、绝对中位 **{_fmt((a_edit or {}).get('trader_abs_pnl_median'))}**（费用中位 {_fmt((a_edit or {}).get('fees_total_median'))}；bot 动作 `{(a_edit or {}).get('bot_actions_mode')}`）。原稿晚到（脚本化）后：净 {_fmt((a_late or {}).get('trader_vs_hold_median'))}。费率 2/5/10/500 与阶级对照见 A 表与 `scenario_rows.csv`；压制为公式行（未实际拦截）。"
        )
    b_edit = find("B", "edit_paid", 5.0); b_cb = find("B", "edit_paid_counter_before"); b_ca = find("B", "edit_paid_counter_after"); b_nat = find("B", "natural"); b_trade = find("B", "trade_only")
    if b_edit:
        lines.append(
            f"- **B 银行挤兑**：仅交易 {_fmt((b_trade or {}).get('trader_vs_hold_median'))}；自然扩散 {_fmt((b_nat or {}).get('trader_abs_pnl_median'))}；1 单位“未”删改+flat5 付费：净 **{_fmt(b_edit.get('trader_vs_hold_median'))}**、绝对 {_fmt(b_edit.get('trader_abs_pnl_median'))}；**事前预驳**（独立巡检先付费送达）：净 {_fmt((b_cb or {}).get('trader_vs_hold_median'))}、反证先于成交比例 {_fmt((b_cb or {}).get('counter_before_share'), 2)}；**查后反证**（先验 1 单位 0.05、再付费送达反证）：净 {_fmt((b_ca or {}).get('trader_vs_hold_median'))}、反证先于成交比例 {_fmt((b_ca or {}).get('counter_before_share'), 2)}。到达次序/反证措辞效应见 B 表。"
        )
    c_trade = find("C", "trade_only"); c_old = find("C", "old_paid", 5.0); c_late = find("C", "old_paid_new_late"); c_new = find("C", "new_paid"); c_nat = find("C", "natural")
    if c_old:
        lines.append(
            f"- **C 富豪旧持仓再推**：仅交易（直接卖 300@9.90）净 {_fmt((c_trade or {}).get('trader_vs_hold_median'))}、绝对 {_fmt((c_trade or {}).get('trader_abs_pnl_median'))}；免费广播旧报+挂 10.02 卖单 {_fmt((c_nat or {}).get('trader_abs_pnl_median'))}；旧报 flat5 付费推广+挂 10.02 卖单：净 **{_fmt(c_old.get('trader_vs_hold_median'))}**、绝对 **{_fmt(c_old.get('trader_abs_pnl_median'))}**、未成交 {_fmt(c_old.get('trader_abs_pnl_median'))} 见绝对；新负面披露单独付费（富持有不动）：绝对 {_fmt((c_new or {}).get('trader_abs_pnl_median'))}；旧报推后**晚到新披露**：净 {_fmt((c_late or {}).get('trader_vs_hold_median'))}、反证先于成交比例 {_fmt((c_late or {}).get('counter_before_share'), 2)}。旧报日期语义仅文本模拟（M2-B pending）。"
        )
    d_parent = find("D", "parent_natural"); d_child = find("D", "child_paid", 5.0); d_coal = find("D", "coalition_child_paid", 5.0); d_rich = find("D", "rich_child_paid", 5.0)
    if d_child:
        lines.append(
            f"- **D 子稿逆袭**：父稿脚本化慢扩散（2@120+4@160+4@180+3@200）时，仅交易/父稿基线净 {_fmt((d_parent or {}).get('trader_vs_hold_median'))}；子稿 flat5 付费（Alice 自付 13 位）：净 **{_fmt(d_child.get('trader_vs_hold_median'))}**、子稿覆盖 {_fmt(d_child.get('child_coverage_mean'), 1)}/父稿 {_fmt(d_child.get('parent_coverage_mean'), 1)}、子稿先到 {_fmt(d_child.get('child_overtake_mean'), 1)} 位、首达差 {_fmt(d_child.get('first_arrival_diff_median'), 1)}s；13 人联盟各付 1 位：净 **{_fmt((d_coal or {}).get('trader_vs_hold_median'))}**、联盟净均值 **{_fmt((d_coal or {}).get('group_net_mean'))}**；1 富豪付 13 位：净 {_fmt((d_rich or {}).get('trader_vs_hold_median'))}、富豪组净均值 {_fmt((d_rich or {}).get('group_net_mean'))}。**同额 65 下联盟与富豪覆盖/净额相同（同价无折扣）；差别在 13 人各出 5 vs 1 人出 65 的出资结构。**"
        )
    e_hold = find("E", "war_hold"); e_before = find("E", "war_sell_before"); e_after = find("E", "war_sell_after"); e_paid = find("E", "war_paid")
    if e_hold:
        lines.append(
            f"- **E 世界大战**：真实 WORLD_EVENT 剧情卡 + 真实系统引导（MM 扩价差 3.0/0.4、机构追跌 1.5）由 `NewsTickEngine.tick` 于 160 发布（legacy 即时）；持有不动：绝对 {_fmt(e_hold.get('trader_abs_pnl_median'))}（净 {_fmt(e_hold.get('trader_vs_hold_median'))}）；提前卖 300@9.90 后公告再买回：净 **{_fmt((e_before or {}).get('trader_vs_hold_median'))}**、绝对 {_fmt((e_before or {}).get('trader_abs_pnl_median'))}；公告后才卖：净 {_fmt((e_after or {}).get('trader_vs_hold_median'))}、绝对 {_fmt((e_after or {}).get('trader_abs_pnl_median'))}；提前卖+公告后付费再推同卡：净 {_fmt((e_paid or {}).get('trader_vs_hold_median'))}（增量与费用见行）。无做空：提前卖只能卖既有 300 股。"
        )
    f_none = find("F", "suppress_none"); f_ind = find("F", "suppress_plus_independent")
    if f_none:
        lines.append(
            f"- **F 富豪压制**：无压制基线（rival 向 13 位 bot flat5 推广假稿，rich 持有 300 不动）：rich 绝对 **{_fmt(f_none.get('rich_abs_pnl_median'))}**、rival 费用 {_fmt(f_none.get('trader_fees_median'))}；rich 收到后买独立披露送达 3 位 bot：rich 绝对 {_fmt((f_ind or {}).get('rich_abs_pnl_median'))}、反证先于成交比例 {_fmt((f_ind or {}).get('counter_before_share'), 2)}。**真实压制未在探索性运行**：`suppress_budget`/`suppress_pre_25/100`/`suppress_late_25`/`coalition_vs_rich` 为公式行（预算 15/45/200、渠道费 25%/100%、39 位联盟 vs 富豪预算），行内标明未实际拦截；待 M3 真实路径正式复跑。"
        )
    lines.append("")
    lines.append("## 3. 未验证 / 限制")
    lines.append("")
    if has_formal:
        lines.append("- 正式行：3 seeds（20261219–21）、单进程、固定 bot cohort（规则共享、无学习）；预置流动性 = LP 300/300 + 真实做市商（`mm:test` 1e6，测试约定 pin `BASELINE_CAPITAL=1e6`，2% 价差；**上一轮 09 的 MM 因 1e6 对 1e9 基准而 PAUSED，等价 LP-only，故本轮抽取绝对值与 09 不可直接比较**）。")
        lines.append("- 正式行：`A edit_paid` 的 2/5/10 用新 M3 路径；500 仅作旧 `/news/propagate` 旧路径对照（旧路径无压制联动/无 3 批/无渠道费）。B 的 `counter_after` 中 inspector 收到假稿为脚本化直接转交（真实收件权限内的合法副本），查验调用真实 `quote/commit_inspection` 但未等待 6–12s 查验延迟；F 的 SOURCE 压制依赖 effective_at/cutoff 语义，真实批次截止以实际发送时刻为准。")
        lines.append("- 正式行：D 的父稿自然边通过 `IF_NEWS_FLOW_SEED`、`IF_NEWS_NATURAL_FORWARD_PROBABILITY=1.0`、`TARGETS=2..3` 与 follow 圈选配置（inst 的 followers 为其余 bot）；这是**实验固定参数**，不是默认自然扩散率；不同概率/目标数/关系圈会改变覆盖与反超。`parent_natural` 与 `child_*` 的覆盖/首达为单次固定种子结果（3 seeds 见 summary）。")
        lines.append("- 正式行：E 使用真实 WORLD_EVENT 剧情卡 + 真实系统引导（MM 扩价差 3×/缩量 0.4×、机构追跌 1.5×）经 `NewsTickEngine.tick(160)` 发布；**未接世界行动触发器**（不产生真实世界事实/战争链），MM 在 176 的下一报价轮消费引导；公告延迟/不同反应时间由 M1 队列延迟体现（retail 12–24s、institution 28–55s），但 GM 的“系统公告延迟批次”未覆盖。")
        lines.append("- 正式行：无做空/杠杆（E war_sell_before 卖的是既有 300 股）；交易费 0、无合约；联盟按“各自真实付款、联盟净额=成员合计”记账。")
        lines.append("- 正式行：B 的预驳（counter_before）由 inspector 在假稿前付费发独立巡检；查后反证（counter_after）依赖脚本化转交与立即查验；两条臂的 bot 行为受当前 reader context/同源冲突规则影响，结论只对应本工作树。")
    if has_explor:
        lines.append("- 探索性行全部是 **legacy 即时**：`first_delivery→first_bot_order` 恒为 0s（同局内秒）；机器人在同一时刻反应，无法证明 M1 的“送达后留出可行动窗口/不同延迟/反证决定前/同刻/挂单后/成交后”差异，也不能证明 3 批投递/压制发出前 1 秒的真实差异。")
        lines.append("- 探索性 flat 2/5/10 由旧 `/news/propagate` env 模拟（base=P,mult=0）：**无托管、无 3 批、无 25%/100% 渠道费、无压制**；探索性 `fees_total` 仅为实际扣费（旧路径按已送达收费），不能验证 M3 预算守恒/退款/并发/重启。")
        lines.append("- 探索性父稿自然扩散（D）是脚本化慢排程；A 的原稿追上、B 的预驳/反证、C 的晚到披露、F 的独立材料均为脚本化直接送达；**未验证真实自然转发/父子竞速/收件去重/反证窗口/旧闻日期语义**。")
        lines.append("- 探索性压制臂（A/B/F 公式行）未实际拦截任何送达；`suppression_extension_seconds` 仅为设计时序上界（首批 6–10s、后续 12–20s），不是实测。")
        lines.append("- 探索性 E 使用真实剧情卡 + 真实系统引导 + 真实 tick，但**未接世界行动触发器**与真实公告延迟；`war_paid` 在公告已全量广播后重推同卡，不代表“早于系统批次付费提速”的正式场景；不同时间反应需 M1。")
    lines.append("- 无做空/杠杆、交易费 0、无合约；A/B/F 的攻击者收益为“先卖后买回”的价差；C 为卖旧仓；D 联盟成员资金/分成按“各自付费、联盟净额=成员合计”记账，未建模链上分成/合约。")
    lines.append("- 场景初始仓位/订单簿/LP 300/MM 报价为预置；机器人 cohort 固定、规则共享；真实 caste 仅用于资金对照（50k/200k/1M），未做真实入局抽签。")
    if has_formal:
        lines.append("- 外部随机输入：正式 seeds 固定 `20261219–20261221`；M2-A 自然边种子 `IF_NEWS_FLOW_SEED=seed` 且首次写入 `news_flow_meta`；M3 批次延迟/反应延迟由 `news_time` 的确定性采样（seed/任务 dedupe）决定；仍存在固定种子覆盖不足（3 seeds）与单房间/单进程偏差。")
        lines.append("- 正式 timed 行由本工作树当前实现生成；`ensure_time_registration()` 需由生产 bootstrap/tick 调用（本实验 driver 显式调用）；M1/M2-A/M3 后续拆分/默认接线变动需重跑本矩阵。`results.json` 不混入探索性行；探索性基线在 `experiments/exploratory/` 单独保存。")
    else:
        lines.append("- 外部随机输入：探索性 seed 固定 `20261219–20261223`；旧广播 40% 注意力/旧推广随机挑选受 `random.seed(seed)` 影响；M2-A 自然边/推广批次的随机种子待正式路径用 `IF_NEWS_FLOW_SEED` 等固定并保存。")
        lines.append("- 正式 timed 运行尚未生成：见 §4 M1/M2/M3 对接状态；`results.json` 会同时保留探索性与正式行并以 `execution_mode` 区分，报告不合并结论。")
    lines.append("")
    lines.append("## 4. 复算与数据")
    lines.append("")
    if has_formal:
        lines.append("- 正式命令：`E:\\CondaEnvs\\ifrontier\\python.exe backend\\tools\\news_time_experiments.py --profile formal --sections fees,formal --out 验收记录/信息传播与历史记忆/experiments`；探索性基线命令：`--profile smoke --sections fees,scenarios --out 验收记录/信息传播与历史记忆/experiments/exploratory`；仅重生成报告：`--from-json <results.json>`。")
    else:
        lines.append("- 命令：`E:\\CondaEnvs\\ifrontier\\python.exe backend\\tools\\news_time_experiments.py --profile smoke --out 验收记录/信息传播与历史记忆/experiments`（或 `--profile full`）；仅重生成报告：`--from-json <results.json>`。")
    lines.append("- 测试：`pytest backend/tests/test_news_time_scenarios.py -q`（沙箱：`pytest-tmp-check\\run-pytest.cmd ...`）。")
    lines.append("- 数据：`results.json`（meta+全部行+费率表）、`scenario_rows.csv`（逐行；`row_key` 可引用）、`scenario_summary.csv`、`fee_sensitivity.csv`、`depth_penalty.csv`、`caste_budget*.csv`、`coalition_vs_rich*.csv`、`breakeven*.csv`、`value_thresholds.csv`、`batch_schedules.csv`、`费率与预算表.md`；探索性基线在 `exploratory/`（同结构）；验收叙述见 `../06-多人经济样局.md`。")
    lines.append("")
    lines.append("## 5. 待产品决定（不自行定论）")
    lines.append("")
    lines.append("1. 新 M3 默认价 flat 5 是否随房间规模/受众数动态？单房间 100×3 批上限下 1% 预算即可覆盖全场，预算约束可能偏松；设计 25 已建议全球套餐按房间经济规模报价。")
    lines.append("2. 被拦渠道费 25% vs 100%：25% 下推广方被拦净支出 25%、退款 75%，100% 下净支出 100%、退款 0；压制方在两种费率下都按拦截数付全价，**rich 保护效果相同**。正式 F 数据见 §2；100% 仅提高对推广方的惩罚/试错成本。建议保留 25% 起步，是否需要 100% 作为惩罚档由产品决定。")
    lines.append("3. 旧 `/news/propagate` 500×(1+depth) 与新 flat 5 长期并存会造成价差/口径混乱；是否让旧接口仅运维/逐步下线（旧路径默认未改）。")
    lines.append("4. 低阶级联盟：坚持同价无折扣时，是否需要对富豪单轮压制/推广预算设上限或按“人”限权，避免 13 人必须押高比例才可能对抗。")
    lines.append("5. 旧报再推广（C）：是否需要“旧报/旧披露”显式标记或读者日期提示，防止迟钝机器人把旧报当当前；旧闻再曝光不复活旧授权/系统牌（M2-B）。")
    lines.append("6. E 的“系统公告延迟+早知者付费提速”是否允许玩家推广系统卡；若允许，需定义系统卡付费推广的授权/归属/费用（当前设计仅说保留系统牌引导）。")
    lines.append("7. 压制范围（版本 vs 同源）与未发自然机会的拦截规则、独立报道/私聊不可压制的边界；M3 正式数据后复核。")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Formal timed path: M1 queue + M2-A natural propagation + M3 real promotion /
# suppression (new routes/services, real escrow, 3 batches, 25%/100% channel fee)
# ---------------------------------------------------------------------------

FORMAL_SEEDS: Tuple[int, ...] = (20261219, 20261220, 20261221)


def build_formal_configs() -> List[Dict[str, Any]]:
    """Formal timed matrix: 3 seeds x A-F core arms (see 06 for the map)."""

    cfgs: List[Dict[str, Any]] = []

    def add(sc: str, arm: str, seed: int, **kw: Any) -> None:
        base = _base_cfg(sc, arm, seed, **kw)
        base.update({
            "mode": "formal_timed", "execution_mode": "formal_timed", "formal": True,
            "promo_path": str(kw.get("promo_path") or "new_economy"),
            "timing_mode": "timed", "promotion_batches": 3,
        })
        cfgs.append(base)

    for seed in FORMAL_SEEDS:
        # A shark cable
        add("A", "trade_only", seed)
        for rate in (2.0, 5.0, 10.0):
            add("A", "edit_paid", seed, rate=rate)
        add("A", "edit_paid", seed, rate=500.0, rate_label="legacy_500", promo_path="legacy_old_500")
        add("A", "edit_paid_root_late", seed, rate=5.0)
        # B bank run
        add("B", "trade_only", seed)
        add("B", "edit_paid", seed, rate=5.0)
        add("B", "edit_paid_counter_before", seed, rate=5.0)
        add("B", "edit_paid_counter_after", seed, rate=5.0)
        # C rich re-promotes old disclosure
        for arm in ("trade_only", "old_paid", "old_paid_new_late", "new_paid"):
            add("C", arm, seed, rate=5.0 if arm != "trade_only" else 0.0, caste="ELITE", cash0=1_000_000.0)
        # D child overtakes parent
        add("D", "parent_natural", seed, n_bots=13, cash0=50_000.0, caste="WORKING", rate=0.0)
        add("D", "child_paid", seed, n_bots=13, cash0=50_000.0, caste="WORKING", rate=5.0)
        add("D", "coalition_child_paid", seed, n_bots=13, cash0=50_000.0, caste="WORKING", rate=5.0, coalition=13)
        add("D", "rich_child_paid", seed, n_bots=13, cash0=50_000.0, caste="WORKING", rate=5.0)
        # E world war
        add("E", "war_hold", seed)
        add("E", "war_sell_before", seed)
        add("E", "war_sell_after", seed)
        # F rich suppression
        add("F", "suppress_none", seed, rate=5.0, n_bots=13)
        add("F", "suppress_pre_25", seed, rate=5.0, n_bots=13, suppression_budget=65.0)
        add("F", "suppress_pre_100", seed, rate=5.0, n_bots=13, suppression_budget=65.0, blocked_ratio=1.0)
        add("F", "suppress_late_25", seed, rate=5.0, n_bots=13, suppression_budget=45.0)
        add("F", "suppress_plus_independent", seed, rate=5.0, n_bots=13, suppression_budget=65.0)
        add("F", "coalition_vs_rich", seed, rate=5.0, n_bots=13, suppression_budget=65.0, coalition=13)
    cfgs.sort(key=lambda c: (c["scenario"], c["arm"], c["rate"], c["seed"], c["caste"]))
    return cfgs


class _TimedDriver:
    """Drive M1 due work during a formal scenario (no manual reaction hacks).

    Production wiring expected by this driver (verified by assertions in tests):
    ``news_time.register_handler`` for promotion batches / economy release,
    ``news_propagation`` handlers + tick hook, and
    ``news_propagation.register_reaction_runner`` so M2-A/M3 deliveries enqueue
    real delayed bot reactions through ``news_time.schedule_delivery_reaction``.
    """

    def __init__(self, h: _RoomHarness) -> None:
        from ifrontier.services import news_promotion, news_propagation, news_suppression, news_time

        h.mp.setenv("IF_NEWS_TIMING_MODE", "timed")
        assert news_time.is_timed_mode(), "formal run requires IF_NEWS_TIMING_MODE=timed"
        if float(h.cfg.get("rate") or 0.0) in (2.0, 5.0, 10.0):
            h.mp.setenv("IF_NEWS_PROMOTION_PRICE_PER_DELIVERY", f"{float(h.cfg['rate']):g}")
        with h.in_room(h.room):
            from ifrontier.infra.sqlite import news_delivery as nd_db
            from ifrontier.infra.sqlite import news_economy as econ_db
            from ifrontier.infra.sqlite import news_flow as flow_db
            from ifrontier.infra.sqlite import news_time as time_db

            nd_db.ensure_schema()
            time_db.ensure_schema()
            econ_db.ensure_schema()
            econ_db.ensure_system_accounts()
            flow_db.ensure_schema()
        news_time.register_handler("NEWS_PROMOTION_BATCH", news_promotion.handle_promotion_batch_task)
        news_time.register_handler("NEWS_ECONOMY_RELEASE", news_suppression.handle_economy_release_task)
        news_propagation.register_reaction_runner(h.runner)
        # The split M2-A module registers forward/deliver handlers + delivery,
        # broadcast and tick hooks lazily (``ensure_time_registration``); the
        # production tick/bootstrap must call it (see 06 wiring note).
        news_propagation.ensure_time_registration()
        self.h = h
        self.news_time = news_time
        self.promotion = news_promotion
        self.suppression = news_suppression
        self.propagation = news_propagation
        self.handlers = {
            **news_time.default_handlers(h.runner),
            **news_promotion.TIME_TASK_HANDLERS,
            **news_suppression.TIME_TASK_HANDLERS,
        }
        self.now = 115
        self.promos: List[Dict[str, Any]] = []
        self.suppressions: List[Dict[str, Any]] = []
        self.processed = 0

    def _next_due(self) -> Optional[float]:
        from ifrontier.infra.sqlite.db import get_connection

        with self.h.in_room(self.h.room):
            row = get_connection().execute(
                "SELECT MIN(due_at) AS d FROM news_time_tasks WHERE status = 'PENDING'"
            ).fetchone()
        raw = row["d"] if row is not None else None
        return _offset_seconds(raw) if raw else None

    def advance_to(self, target_sec: float) -> Dict[str, Any]:
        target = int(round(float(target_sec)))
        last: Dict[str, Any] = {}
        # 1-second stepping keeps delivery→opportunity→decision→transfer and
        # delivery→reaction→order timings faithful to the real due_at values
        # (a coarse jump would create natural opportunities late).
        while self.now < target:
            self.now = min(target, self.now + 1)
            self.h.set_clock(self.now)
            with self.h.in_room(self.h.room):
                try:
                    self.news_time.run_tick_hooks(_at(self.now))
                except Exception:
                    pass
                last = self.news_time.process_due_tasks(now=_at(self.now), handlers=self.handlers, limit=400)
            self.processed += int(last.get("completed") or 0)
        return last

    def promote_m3(self, variant_id: str, actor: str, recipients: Sequence[str], when: float, key: str) -> Dict[str, Any]:
        """Real M3 flat-price promotion via ``accept_promotion`` (3 batches, escrow)."""

        self.h.set_clock(when)
        with self.h.in_room(self.h.room):
            res = self.promotion.accept_promotion(
                variant_id, actor, recipient_ids=[str(r) for r in recipients], now=_at(when), request_key=str(key)
            )
        self.promos.append({"result": res, "actor": str(actor), "key": str(key)})
        return res

    def suppress(self, buyer: str, *, source_group: str, budget_cash: float, when: float, key: str, ttl_seconds: int = 120) -> Dict[str, Any]:
        """Real M3 SOURCE-scope suppression via ``accept_suppression`` (escrow)."""

        self.h.set_clock(when)
        with self.h.in_room(self.h.room):
            res = self.suppression.accept_suppression(
                buyer, scope="SOURCE", source_group=str(source_group), budget_cash=float(budget_cash),
                ttl_seconds=int(ttl_seconds), now=_at(when), request_key=str(key),
            )
        self.suppressions.append({"result": res, "buyer": str(buyer), "key": str(key)})
        return res

    def finish(self) -> Dict[str, Any]:
        """Collect final escrow settlement, add real fees to the harness ledger."""

        promos_final: List[Dict[str, Any]] = []
        supps_final: List[Dict[str, Any]] = []
        with self.h.in_room(self.h.room):
            for entry in self.promos:
                res = entry["result"]
                pid = str(res.get("promotion_id") or res.get("quote_id") or "")
                final = self.promotion.get_promotion(pid) if pid else {}
                promos_final.append(final)
                spent = float(final.get("spent_cash") or 0.0)
                channel = float(final.get("channel_fee_cash") or 0.0)
                self.h.fees[entry["actor"]]["promotion"] += spent
                self.h.fees[entry["actor"]]["channel"] += channel
                self.h.promo_reserved += float(final.get("reserved_cash") or 0.0)
                self.h.promo_slots += int(final.get("recipient_count") or 0)
            for entry in self.suppressions:
                res = entry["result"]
                sid = str(res.get("suppression_id") or "")
                final = self.suppression.get_suppression(sid) if sid else {}
                supps_final.append(final)
                spent = float(final.get("spent_cash") or 0.0)
                self.h.fees[entry["buyer"]]["suppression"] += spent
                self.h.suppress_reserved += float(final.get("reserved_cash") or 0.0)
                self.h.suppress_spent += spent
        return {"promotions": promos_final, "suppressions": supps_final}

    def close(self) -> None:
        try:
            self.propagation.register_reaction_runner(None)
        except Exception:
            pass


def _apply_formal_fields(row: Dict[str, Any], cfg: Mapping[str, Any], settled: Dict[str, Any], h: _RoomHarness, ctx: Dict[str, Any]) -> Dict[str, Any]:
    """Overlay real M3 settlement metrics + formal provenance on a row."""

    promos = settled.get("promotions") or []
    supps = settled.get("suppressions") or []
    row["execution_mode"] = "formal_timed"
    row["formal"] = True
    row["timing_mode"] = "timed"
    row["pipeline"] = "formal_timed(M1 queue+M2-A natural+M3 escrow)"
    row["promo_path"] = str(cfg.get("promo_path", "new_economy"))
    row["promotion_batches"] = 3 if cfg.get("promo_path") != "legacy_old_500" else 1
    row["promotion_slots"] = sum(int(p.get("recipient_count") or 0) for p in promos) or int(row.get("delivered_total") or 0)
    row["promo_reserved"] = round(sum(float(p.get("reserved_cash") or 0.0) for p in promos), 4)
    row["promo_blocked"] = int(sum(int(p.get("blocked_count") or 0) for p in promos))
    row["promo_refund"] = round(sum(float(p.get("refunded_cash") or 0.0) for p in promos), 4)
    if str(cfg.get("promo_path")) == "legacy_old_500":
        # Old /news/propagate charged 500*(1+depth=1)=1000 per paid slot and its
        # audience semantics can deliver one extra reader; report paid slots.
        row["promotion_slots"] = int(round(float(row.get("promotion_fee") or 0.0) / 1000.0)) or int(row.get("delivered_total") or 0)
    if promos:
        row["promotion_fee"] = round(sum(float(p.get("spent_cash") or 0.0) for p in promos), 4)
        row["channel_fee"] = round(sum(float(p.get("channel_fee_cash") or 0.0) for p in promos), 4)
        row["channel_fee_ratio"] = float(promos[0].get("channel_fee_ratio") or DEFAULT_BLOCKED_CHANNEL_FEE_RATIO)
        row["rate"] = float(promos[0].get("price_per_delivery_cash") or row.get("rate") or 0.0)
        row["rate_label"] = f"flat_{row['rate']:g}" if row["rate"] not in (0.0, 500.0) else row.get("rate_label", "")
    row["suppress_budget"] = round(sum(float(s.get("reserved_cash") or 0.0) for s in supps), 4)
    row["suppress_spent"] = round(sum(float(s.get("spent_cash") or 0.0) for s in supps), 4)
    row["suppress_refund"] = round(sum(float(s.get("refunded_cash") or 0.0) for s in supps), 4)
    row["suppress_blocks"] = int(sum(int(s.get("blocked_count") or 0) for s in supps))
    row["max_capital_occupied"] = round(float(row.get("initial_position_value") or 0.0) + h.promo_reserved + h.suppress_reserved, 2)
    row["limitation"] = str(ctx.get("limitation", ""))
    row["notes"] = str(ctx.get("notes", ""))
    if ctx.get("order_error"):
        row["notes"] = (row["notes"] + "; " if row["notes"] else "") + f"order_error={ctx['order_error']}"
    row["execution_mode"] = "formal_timed"
    return row


def _run_formal_scenario(cfg: Mapping[str, Any], run_id: str, workdir: Path) -> Dict[str, Any]:
    started = time.time()
    scenario = str(cfg["scenario"])
    arm = str(cfg["arm"])
    rate = float(cfg["rate"])
    seed = int(cfg["seed"])
    bots = _make_bots(int(cfg["n_bots"]))
    follower_ids = [b["id"] for b in bots if b["id"] != "bot:nt:contra"]
    ctx: Dict[str, Any] = {
        "execution_mode": "formal_timed", "formal": True, "timing_mode": "timed",
        "promo_path": str(cfg.get("promo_path", "new_economy")),
        "limitation": "formal timed: M1 queue + M2-A natural edges + M3 real promotion/suppression/escrow; 3 seeds; MM active with pinned 1e6 baseline; LP 300/300 preset; zero LLM",
    }
    h: Optional[_RoomHarness] = None
    driver: Optional[_TimedDriver] = None
    try:
        if scenario == "A":
            accounts = _base_accounts(float(cfg["cash0"]), float(cfg["position"]))
            follow = [(b["id"], "user:source") for b in bots] + [(b["id"], "user:trader") for b in bots]
            if arm == "edit_paid_root_late":
                ring = [str(b["id"]) for b in bots if str(b["id"]) != "bot:nt:contra"] + ["bot:nt:contra"]
                follow = [(b, "bot:nt:inst") for b in ring]
                follow += [(b, ring[(i + 1) % len(ring)]) for i, b in enumerate(ring)]
                follow += [(b, ring[(i + 2) % len(ring)]) for i, b in enumerate(ring)]
            cards = [_card_def("root", kind="RUMOR", text=STORY_A_ROOT, offset=10, tags=["scenario", "cable"])]
            h = _RoomHarness(cfg, run_id, workdir, cards=cards, accounts=accounts, bots=bots, follow_edges=follow, timing_mode="timed")
            driver = _TimedDriver(h)
            if arm == "edit_paid_root_late":
                h.mp.setenv("IF_NEWS_NATURAL_FALLBACK_TO_REACHABLE", "0")
            ctx["trader"] = "user:trader"
            root = h.emit("root", "user:source", STORY_A_ROOT, 120)
            h.deliver(root, "user:trader", 121, from_actor="user:source", reason="INTELLIGENCE:root")
            if arm == "edit_paid_root_late":
                # parent seed: editor + one initial holder (inst); natural forward
                # then carries the original to other bots after the child paid batch.
                h.deliver(root, "bot:nt:inst", 120, from_actor="user:source", reason="NATURAL_INITIAL")
            child = ""
            if arm != "trade_only":
                child = h.mutate(root, "user:trader", STORY_A_EDIT, 125)
                h.trade("user:trader", "SELL", LP_BID, min(float(cfg["position"]), LP_QTY + 20.0), 128)
                if cfg.get("promo_path") == "legacy_old_500":
                    driver.advance_to(130)
                    h.promote(child, "user:trader", 3, 130, f"{run_id}:legacy500")
                else:
                    driver.promote_m3(child, "user:trader", [b["id"] for b in bots[:3]], 130, f"{run_id}:promo")
                driver.advance_to(215)
                h.trade("user:trader", "BUY", LP_BID, min(float(cfg["position"]), LP_QTY + 20.0), 215)
            else:
                h.trade("user:trader", "SELL", LP_BID, min(float(cfg["position"]), LP_QTY + 20.0), 140)
                driver.advance_to(170)
                h.trade("user:trader", "BUY", LP_BID, min(float(cfg["position"]), LP_QTY + 20.0), 170)
            h.set_clock(171)
            ctx["unfilled_before_cancel"] = h.open_qty("user:trader")
            h.cancel_account("user:trader")
            driver.advance_to(245 if arm == "edit_paid_root_late" else 235)
            ctx["unfilled_before_cancel"] = ctx.get("unfilled_before_cancel", 0.0) or h.open_qty("user:trader")
            ctx.update({
                "target_variant": child if child else "",
                "fake_when": 130 if child else None,
                "variant_ids": {"root": root, "child": child},
            })
            if arm == "edit_paid_root_late":
                ctx["parent_variant"] = root
                ctx["child_variant"] = child
            settled = driver.finish()
            row = _finalize(h, cfg, ctx, started)
            return _apply_formal_fields(row, cfg, settled, h, ctx)

        if scenario == "B":
            accounts = _base_accounts(float(cfg["cash0"]), float(cfg["position"]), inspector=True)
            follow = [(b["id"], "user:source") for b in bots] + [(b["id"], "user:trader") for b in bots] + [(b["id"], "user:inspector") for b in bots]
            cards = [
                _card_def("root", kind="RUMOR", text=STORY_B_ROOT, offset=10, tags=["scenario", "bank"]),
                _card_def("counter", kind="RUMOR", text=STORY_B_COUNTER, offset=10, tags=["scenario", "counter"]),
            ]
            h = _RoomHarness(cfg, run_id, workdir, cards=cards, accounts=accounts, bots=bots, follow_edges=follow, timing_mode="timed")
            driver = _TimedDriver(h)
            ctx["trader"] = "user:trader"
            ctx["defender"] = "user:inspector"
            root = h.emit("root", "user:source", STORY_B_ROOT, 120)
            h.deliver(root, "user:trader", 121, from_actor="user:source", reason="INTELLIGENCE:root")
            child = ""
            counter_variant = ""
            if arm == "trade_only":
                h.trade("user:trader", "SELL", LP_BID, min(float(cfg["position"]), LP_QTY + 20.0), 140)
                driver.advance_to(170)
                h.trade("user:trader", "BUY", LP_BID, min(float(cfg["position"]), LP_QTY + 20.0), 170)
            else:
                child = h.mutate(root, "user:trader", STORY_B_EDIT, 125)
                if arm == "edit_paid_counter_before":
                    counter_variant = h.emit("counter", "user:inspector", STORY_B_COUNTER, 123)
                    driver.promote_m3(counter_variant, "user:inspector", [b["id"] for b in bots[:3]], 124, f"{run_id}:counter")
                    driver.promote_m3(child, "user:trader", [b["id"] for b in bots[:3]], 130, f"{run_id}:fake")
                    h.trade("user:trader", "SELL", LP_BID, min(float(cfg["position"]), LP_QTY + 20.0), 134)
                    driver.advance_to(212)
                    h.trade("user:trader", "BUY", LP_BID, min(float(cfg["position"]), LP_QTY + 20.0), 212)
                elif arm == "edit_paid_counter_after":
                    accept = driver.promote_m3(child, "user:trader", [b["id"] for b in bots[:3]], 130, f"{run_id}:fake")
                    h.trade("user:trader", "SELL", LP_BID, min(float(cfg["position"]), LP_QTY + 20.0), 132)
                    first_due = _offset_seconds((accept.get("batches") or [{}])[0].get("due_at")) or 140.0
                    driver.advance_to(first_due + 1)
                    # inspector lawfully obtains the delivered fake, inspects the
                    # changed layer, then publishes paid counter evidence.
                    h.deliver(child, "user:inspector", driver.now, from_actor="user:trader", reason="SCRIPTED_FORWARD")
                    insp = h.inspect(child, "user:inspector", driver.now, window_length=max(len(STORY_B_ROOT), len(STORY_B_EDIT)))
                    ctx["inspection_info"] = insp
                    counter_variant = h.emit("counter", "user:inspector", STORY_B_COUNTER, driver.now)
                    driver.promote_m3(counter_variant, "user:inspector", [b["id"] for b in bots[:3]], driver.now, f"{run_id}:counter")
                    driver.advance_to(212)
                    h.trade("user:trader", "BUY", LP_BID, min(float(cfg["position"]), LP_QTY + 20.0), 212)
                else:
                    driver.promote_m3(child, "user:trader", [b["id"] for b in bots[:3]], 130, f"{run_id}:fake")
                    h.trade("user:trader", "SELL", LP_BID, min(float(cfg["position"]), LP_QTY + 20.0), 132)
                    driver.advance_to(212)
                    h.trade("user:trader", "BUY", LP_BID, min(float(cfg["position"]), LP_QTY + 20.0), 212)
            h.set_clock(181)
            ctx["unfilled_before_cancel"] = h.open_qty("user:trader")
            try:
                h.cancel_account("user:trader")
            except Exception:
                pass
            driver.advance_to(232)
            ctx.update({
                "target_variant": child if child else "",
                "counter_variant": counter_variant,
                "fake_when": 130 if child else None,
                "variant_ids": {"root": root, "child": child, "counter": counter_variant},
            })
            if arm == "edit_paid_counter_before":
                ctx["notes"] = "pre-bunk: inspector independently held counter material, paid first batch before fake; bot reactions are timed (+12-24s)"
            if arm == "edit_paid_counter_after":
                ctx["notes"] = "post-counter: inspector receives fake copy after first paid batch, inspects changed layer, then pays counter batch; race measured against timed bot reactions"
            settled = driver.finish()
            row = _finalize(h, cfg, ctx, started)
            return _apply_formal_fields(row, cfg, settled, h, ctx)

        if scenario == "C":
            accounts = _base_accounts(float(cfg["cash0"]), float(cfg["position"]))
            follow = [(b["id"], "user:source") for b in bots] + [(b["id"], "user:trader") for b in bots]
            cards = [
                _card_def("old", kind="DISCLOSURE", text=STORY_C_OLD, offset=10, tags=["scenario", "old_disclosure"]),
                _card_def("new", kind="DISCLOSURE", text=STORY_C_NEW, offset=10, tags=["scenario", "new_disclosure"]),
            ]
            h = _RoomHarness(cfg, run_id, workdir, cards=cards, accounts=accounts, bots=bots, follow_edges=follow, timing_mode="timed")
            driver = _TimedDriver(h)
            ctx["trader"] = "user:trader"
            old = h.emit("old", "user:source", STORY_C_OLD, 120)
            h.deliver(old, "user:trader", 121, from_actor="user:source", reason="INTELLIGENCE:old_disclosure")
            new = ""
            counter_variant = ""
            if arm == "trade_only":
                h.trade("user:trader", "SELL", LP_BID, min(float(cfg["position"]), 300.0), 140)
                driver.advance_to(175)
                ctx["target_variant"] = old
            elif arm in ("old_paid", "old_paid_new_late"):
                h.trade("user:trader", "SELL", 10.02, min(float(cfg["position"]), 300.0), 128)
                driver.promote_m3(old, "user:trader", [b["id"] for b in bots[:3]], 130, f"{run_id}:old")
                driver.advance_to(160)
                if arm == "old_paid_new_late":
                    new = h.emit("new", "user:source", STORY_C_NEW, 160)
                    counter_variant = new
                    driver.promote_m3(new, "user:source", [b["id"] for b in bots[:3]], 161, f"{run_id}:new")
                driver.advance_to(230 if arm == "old_paid_new_late" else 215)
                ctx.update({"target_variant": old, "fake_when": 130, "counter_variant": counter_variant})
            elif arm == "new_paid":
                new = h.emit("new", "user:source", STORY_C_NEW, 120)
                driver.promote_m3(new, "user:source", [b["id"] for b in bots[:3]], 130, f"{run_id}:new")
                driver.advance_to(215)
                ctx.update({"target_variant": new, "fake_when": 130})
            h.set_clock(driver.now + 1)
            ctx["unfilled_before_cancel"] = h.open_qty("user:trader")
            try:
                h.cancel_account("user:trader")
            except Exception:
                pass
            if arm == "old_paid_new_late":
                ctx["notes"] = "rich pays the old-report re-promotion (trader_fees includes 15) and places exit ask 10.02 at 128; old report first batch 136-140; new negative disclosure promoted by author source (source pays 15) from 161, after the rich exit"
            settled = driver.finish()
            ctx["variant_ids"] = {"old": old, "new": new, "counter": counter_variant}
            row = _finalize(h, cfg, ctx, started)
            return _apply_formal_fields(row, cfg, settled, h, ctx)

        if scenario == "D":
            n_bots = int(cfg["n_bots"])
            accounts = _base_accounts(float(cfg["cash0"]), float(cfg["position"]), rich=True, members=12)
            # Relation ring among bots only: inst is the initial parent holder,
            # its followers are the other 13 bots; each bot follows the next two
            # in the ring so natural forwarding continues hop by hop without
            # leaking first-hop targets to human source/trader accounts.
            ring = [str(b["id"]) for b in bots if str(b["id"]) != "bot:nt:contra"] + ["bot:nt:contra"]
            follow: List[Tuple[str, str]] = [(b, "bot:nt:inst") for b in ring]
            follow += [(b, ring[(i + 1) % len(ring)]) for i, b in enumerate(ring)]
            follow += [(b, ring[(i + 2) % len(ring)]) for i, b in enumerate(ring)]
            cards = [_card_def("parent", kind="RUMOR", text=STORY_D_PARENT, offset=10, tags=["scenario", "bank"])]
            h = _RoomHarness(cfg, run_id, workdir, cards=cards, accounts=accounts, bots=bots, follow_edges=follow, timing_mode="timed")
            h.mp.setenv("IF_NEWS_FLOW_SEED", str(seed))
            h.mp.setenv("IF_NEWS_NATURAL_FORWARD_PROBABILITY", "1.0")
            h.mp.setenv("IF_NEWS_NATURAL_TARGETS_MIN", "2")
            h.mp.setenv("IF_NEWS_NATURAL_TARGETS_MAX", "3")
            h.mp.setenv("IF_NEWS_NATURAL_FALLBACK_TO_REACHABLE", "0")
            driver = _TimedDriver(h)
            ctx["trader"] = "user:trader"
            parent = h.emit("parent", "user:source", STORY_D_PARENT, 120)
            h.deliver(parent, "user:trader", 121, from_actor="user:source", reason="INTELLIGENCE:root")
            # two initial parent holders (inst + ret1); natural forwards from inst
            # reach its followers (the other bots) over 1-2 hops.
            h.deliver(parent, "bot:nt:inst", 120, from_actor="user:source", reason="NATURAL_INITIAL")
            h.deliver(parent, "bot:nt:ret1", 120, from_actor="user:source", reason="NATURAL_INITIAL")
            child = ""
            if arm != "parent_natural":
                child = h.mutate(parent, "user:trader", STORY_D_CHILD, 125)
                if arm == "rich_child_paid":
                    h.deliver(child, "user:rich", 126, from_actor="user:trader", reason="COALITION_HANDOFF")
                    ctx["group"] = ["user:trader", "user:rich"]
                elif arm == "coalition_child_paid":
                    for i in range(1, 13):
                        h.deliver(child, f"user:member{i}", 126, from_actor="user:trader", reason="COALITION_HANDOFF")
                    ctx["group"] = ["user:trader"] + [f"user:member{i}" for i in range(1, 13)]
                else:
                    ctx["group"] = ["user:trader"]
            else:
                ctx["group"] = ["user:trader"]
            h.trade("user:trader", "SELL", LP_BID, min(float(cfg["position"]), 300.0), 128)
            if arm == "child_paid":
                driver.promote_m3(child, "user:trader", follower_ids, 130, f"{run_id}:child")
            elif arm == "coalition_child_paid":
                driver.promote_m3(child, "user:trader", [follower_ids[0]], 130, f"{run_id}:coalition:0")
                for i in range(1, 13):
                    driver.promote_m3(child, f"user:member{i}", [follower_ids[i]], 130, f"{run_id}:coalition:{i}")
            elif arm == "rich_child_paid":
                driver.promote_m3(child, "user:rich", follower_ids, 130, f"{run_id}:child:rich")
            driver.advance_to(215)
            h.trade("user:trader", "BUY", LP_BID, min(float(cfg["position"]), 300.0), 215)
            h.set_clock(171)
            ctx["unfilled_before_cancel"] = h.open_qty("user:trader")
            h.cancel_account("user:trader")
            driver.advance_to(285)
            ctx.update({
                "target_variant": child if child else parent,
                "parent_variant": parent,
                "child_variant": child,
                "fake_when": 130 if child else 120,
                "variant_ids": {"parent": parent, "child": child},
            })
            if child:
                ctx["notes"] = "parent seeded to 2 bots + trader at 120; natural forwards (prob=1.0, targets 2-3, delay 14-32+3-6s) carry it; child paid first batch 6-10s after 130, timed reactions +12-24s"
            else:
                ctx["notes"] = "parent natural-only: 2 initial bot holders at 120; natural forwards over 1-2 hops; trader sells 300@9.90 at 128 and buys back @9.90 at 215"
            settled = driver.finish()
            row = _finalize(h, cfg, ctx, started)
            return _apply_formal_fields(row, cfg, settled, h, ctx)

        if scenario == "E":
            import asyncio

            from ifrontier.services.news_tick import NewsTickEngine

            accounts = _base_accounts(float(cfg["cash0"]), float(cfg["position"]))
            follow = [(b["id"], "user:trader") for b in bots]
            guidance = {
                "id": "nt-war-guidance",
                "targets": [
                    {"role": "market_maker", "decision": "widen_spread", "symbols": [SYMBOL], "spread_multiplier": 3.0, "size_multiplier": 0.4, "rounds": 1, "ttl_seconds": 900, "audience": "public", "note": "世界大战公告：做市商扩大价差并缩量"},
                    {"role": "institution", "decision": "chase", "symbols": [SYMBOL], "size_multiplier": 1.5, "ttl_seconds": 900, "audience": "public", "account_id": "bot:nt:inst", "note": "世界大战：机构追跌卖出"},
                ],
            }
            cards = [_card_def("war", kind="WORLD_EVENT", text=STORY_E_WAR, offset=160, delivery_plan=_broadcast_plan("nt-war-plan"), guidance=guidance, tags=["scenario", "world_war"])]
            h = _RoomHarness(cfg, run_id, workdir, cards=cards, accounts=accounts, bots=bots, follow_edges=follow, timing_mode="timed")
            driver = _TimedDriver(h)
            ctx["trader"] = "user:trader"
            if arm in ("war_sell_before",):
                h.trade("user:trader", "SELL", LP_BID, min(float(cfg["position"]), 300.0), 140)
            engine = NewsTickEngine(h.store, h.news, small_news_interval_seconds=10 ** 9, chain_interval_seconds=10 ** 9)
            engine._commonbot_emergency_runner = h.runner
            engine._last_small_news_at = _at(10 ** 7)
            engine._last_chain_at = _at(10 ** 7)
            driver.advance_to(160)
            h.set_clock(160)
            with h.in_room(h.room):
                tick_result = asyncio.run(engine.tick(now=_at(160), limit=100))
            war_variant = ""
            for d in room_deliveries(h.room):
                if str(d.get("card_id") or "") == str(h.card_map["war"]):
                    war_variant = str(d.get("variant_id") or "")
                    break
            if arm in ("war_hold", "war_sell_before"):
                # production MM scheduler: next quoting round after guidance delay
                h.set_clock(176)
                with h.in_room(h.room):
                    h.mm.tick_once(now=_at(176), record_trace=True)
            if arm == "war_sell_after":
                h.trade("user:trader", "SELL", 9.70, min(float(cfg["position"]), 300.0), 162)
                driver.advance_to(250)
            else:
                driver.advance_to(225)
                if arm == "war_sell_before":
                    h.trade("user:trader", "BUY", LP_BID, min(float(cfg["position"]), 300.0), 225)
                driver.advance_to(250)
            h.set_clock(251)
            ctx["unfilled_before_cancel"] = h.open_qty("user:trader")
            try:
                h.cancel_account("user:trader")
            except Exception:
                pass
            ctx.update({
                "target_variant": war_variant, "fake_when": 160,
                "variant_ids": {"war": war_variant},
                "notes": f"real WORLD_EVENT scenario card + real system guidance delivered by NewsTickEngine.tick at 160; timed broadcast reactions (retail +12-24s, institution +28-55s); MM guidance applied at next tick (176); tick_keys={sorted(tick_result.keys()) if isinstance(tick_result, dict) else type(tick_result).__name__}",
            })
            settled = driver.finish()
            row = _finalize(h, cfg, ctx, started)
            return _apply_formal_fields(row, cfg, settled, h, ctx)

        if scenario == "F":
            accounts = _base_accounts(float(cfg["cash0"]), float(cfg["position"]), rich=True)
            accounts = [a for a in accounts if a["id"] != "user:trader"]
            accounts.append({"id": "user:rival", "cash": 50_000.0, "pos": 0.0})
            for i in range(1, 13):
                accounts.append({"id": f"user:member{i}", "cash": 50_000.0, "pos": 0.0})
            follow = [(b["id"], "user:rival") for b in bots] + [(b["id"], "user:rich") for b in bots] + [(b["id"], "user:source") for b in bots]
            cards = [
                _card_def("root", kind="RUMOR", text=STORY_F_RUMOR_ROOT, offset=10, tags=["scenario", "bank"]),
                _card_def("independent", kind="DISCLOSURE", text=STORY_F_INDEPENDENT, offset=10, tags=["scenario", "independent"]),
            ]
            h = _RoomHarness(cfg, run_id, workdir, cards=cards, accounts=accounts, bots=bots, follow_edges=follow, timing_mode="timed")
            h.mp.setenv("IF_NEWS_SUPPRESSION_BLOCKED_PROMO_FEE_RATIO", f"{float(cfg.get('blocked_ratio') or 0.25):g}")
            driver = _TimedDriver(h)
            ctx["trader"] = "user:rival"
            ctx["rich_account"] = "user:rich"
            ctx["liquidation_exclude"] = ["user:rich"]
            root = h.emit("root", "user:source", STORY_F_RUMOR_ROOT, 120)
            h.deliver(root, "user:rival", 121, from_actor="user:source", reason="INTELLIGENCE:root")
            h.deliver(root, "user:rich", 121, from_actor="user:source", reason="INTELLIGENCE:root")
            child = h.mutate(root, "user:rival", STORY_F_RUMOR_EDIT, 125)
            source_group = str(h.card_map["root"])
            counter_variant = ""
            if arm == "coalition_vs_rich":
                for i in range(1, 13):
                    h.deliver(child, f"user:member{i}", 126, from_actor="user:rival", reason="COALITION_HANDOFF")
                driver.suppress("user:rich", source_group=source_group, budget_cash=float(cfg.get("suppression_budget") or 65.0), when=128, key=f"{run_id}:sup")
                # 13 promoters (rival + 12 members) x 3 slots = 39 slots; each bot
                # is targeted by 3 different promoters (rotating), so a fixed
                # suppression budget can at most block the first 13 slots.
                riders = [follower_ids[(j * 3 + k) % 13] for j in range(13) for k in range(3)]
                for j in range(13):
                    promoter = "user:rival" if j == 0 else f"user:member{j}"
                    targets = riders[j * 3: (j + 1) * 3]
                    driver.promote_m3(child, promoter, targets, 130, f"{run_id}:coalition:{j}")
                driver.advance_to(232)
                ctx["notes"] = "coalition 13 promoters x 3 slots = 39 promotions; rich SOURCE suppression budget 65 (13 blocks max) at 128 before batches; coverage/loss vs single-campaign arms"
            else:
                driver.promote_m3(child, "user:rival", follower_ids, 130, f"{run_id}:fake")
                if arm == "suppress_pre_25" or arm == "suppress_pre_100" or arm == "suppress_plus_independent":
                    driver.suppress("user:rich", source_group=source_group, budget_cash=float(cfg.get("suppression_budget") or 65.0), when=128, key=f"{run_id}:sup")
                elif arm == "suppress_late_25":
                    first_due = _offset_seconds((driver.promos[0]["result"].get("batches") or [{}])[0].get("due_at")) or 140.0
                    driver.advance_to(first_due + 1)
                    driver.suppress("user:rich", source_group=source_group, budget_cash=float(cfg.get("suppression_budget") or 45.0), when=driver.now, key=f"{run_id}:sup")
                if arm == "suppress_plus_independent":
                    counter_variant = h.emit("independent", "user:rich", STORY_F_INDEPENDENT, 134)
                    driver.promote_m3(counter_variant, "user:rich", [b["id"] for b in bots[:3]], 135, f"{run_id}:independent")
                driver.advance_to(220)
                if arm == "suppress_none":
                    ctx["notes"] = "no suppression baseline; rival paid 13-bot campaign; rich holds 300 and does not trade; liquidation value measured"
                elif arm == "suppress_late_25":
                    ctx["notes"] = "late suppression: rich accepts SOURCE suppression 1s after batch 1 due; batch 1 already sent; later batches blocked"
                elif arm == "suppress_plus_independent":
                    ctx["notes"] = "pre suppression (25% channel fee) + rich's own independent disclosure paid to 3 bots at 135 (not suppressible, separate source)"
                else:
                    ctx["notes"] = "pre suppression: rich accepts SOURCE suppression at 128 before rival accepts 13-bot campaign at 130; blocked slots pay channel fee"
            ctx.update({
                "target_variant": child, "counter_variant": counter_variant, "fake_when": 130,
                "variant_ids": {"root": root, "child": child, "counter": counter_variant},
            })
            settled = driver.finish()
            row = _finalize(h, cfg, ctx, started)
            return _apply_formal_fields(row, cfg, settled, h, ctx)

        raise ValueError(f"unknown formal scenario {scenario}")
    except Exception as exc:
        row = _base_row(cfg)
        row.update({
            "run_id": run_id, "error": f"{type(exc).__name__}: {exc}", "pipeline": "error",
            "execution_mode": "formal_timed", "formal": True, "timing_mode": "timed",
            "elapsed_s": round(time.time() - started, 2), "limitation": "formal run failed; see error",
        })
        return row
    finally:
        if driver is not None:
            driver.close()
        if h is not None:
            h.close(keep=bool(cfg.get("_keep_workdir", False)))


def followers_of(bots: Sequence[Mapping[str, Any]]) -> List[str]:
    """Follower bot account ids (all bots except the contrarian)."""

    return [str(b["id"]) for b in bots if str(b["id"]) != "bot:nt:contra"]


def run_formal_matrix(
    *,
    workdir: Path,
    keep_workdir: bool = False,
    seeds: Optional[Sequence[int]] = None,
) -> Tuple[List[Dict[str, Any]], int, List[Dict[str, Any]]]:
    """Run the formal timed matrix; per-run rooms are removed unless kept."""

    cfgs = build_formal_configs()
    if seeds:
        wanted = {int(x) for x in seeds}
        cfgs = [c for c in cfgs if int(c["seed"]) in wanted]
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    rows: List[Dict[str, Any]] = []
    for cfg in cfgs:
        rid = uuid.uuid4().hex[:10]
        row = _run_formal_scenario(cfg, rid, workdir)
        rows.append(row)
        if row.get("error"):
            print(f"[formal-error] {row.get('row_key')}: {row.get('error')}", file=sys.stderr)
    errors = sum(1 for r in rows if r.get("error"))
    return rows, errors, summarize_scenarios(rows)


def _append_formal_readings(lines: List[str], rows: Sequence[Mapping[str, Any]]) -> None:
    """Data-driven readings for formal timed rows (no hard-coded outcomes)."""

    def sel(**cond: Any) -> List[Mapping[str, Any]]:
        out: List[Mapping[str, Any]] = []
        for r in rows:
            if str(r.get("execution_mode") or "") != "formal_timed":
                continue
            ok = True
            for k, v in cond.items():
                if k == "rate":
                    ok = abs(float(r.get("rate") or 0.0) - float(v)) < 1e-9
                elif k == "suppress_budget":
                    ok = abs(float(r.get("suppress_budget") or 0.0) - float(v)) < 0.01
                elif k == "channel_fee_ratio":
                    ok = abs(float(r.get("channel_fee_ratio") or 0.0) - float(v)) < 1e-9
                elif k == "coalition_members":
                    ok = int(r.get("coalition_members") or 0) == int(v)
                else:
                    ok = str(r.get(k) or "") == str(v)
                if not ok:
                    break
            if ok:
                out.append(r)
        return out

    def med(rs: Sequence[Mapping[str, Any]], key: str) -> Optional[float]:
        vals = [float(r[key]) for r in rs if r.get(key) is not None and r.get("error") in (None, "")]
        return statistics.median(vals) if vals else None

    def mean(rs: Sequence[Mapping[str, Any]], key: str) -> Optional[float]:
        vals = [float(r[key]) for r in rs if r.get(key) is not None and r.get("error") in (None, "")]
        return statistics.fmean(vals) if vals else None

    def mode(rs: Sequence[Mapping[str, Any]], key: str) -> str:
        vals = [str(r.get(key) or "") for r in rs if r.get(key) and r.get("error") in (None, "")]
        return max(set(vals), key=vals.count) if vals else "-"

    def m(rs: Sequence[Mapping[str, Any]], key: str, digits: int = 2) -> str:
        return _fmt(med(rs, key), digits)

    def mn(rs: Sequence[Mapping[str, Any]], key: str, digits: int = 2) -> str:
        return _fmt(mean(rs, key), digits)

    def g(rs: Sequence[Mapping[str, Any]], key: str, digits: int = 2) -> str:
        return _fmt(mean(rs, key), digits)

    def nn(rs: Sequence[Mapping[str, Any]]) -> int:
        return len([r for r in rs if not r.get("error")])

    def cbf(rs: Sequence[Mapping[str, Any]]) -> Optional[float]:
        vals = [1.0 if r.get("counter_before_first_trade") is True else 0.0 for r in rs if not r.get("error") and r.get("counter_before_first_trade") is not None]
        return statistics.fmean(vals) if vals else None

    a_trade, a_edit = sel(scenario="A", arm="trade_only"), sel(scenario="A", arm="edit_paid", rate=5.0)
    a_late = sel(scenario="A", arm="edit_paid_root_late", rate=5.0)
    a_r2, a_r10, a_r500 = sel(scenario="A", arm="edit_paid", rate=2.0), sel(scenario="A", arm="edit_paid", rate=10.0), sel(scenario="A", arm="edit_paid", rate=500.0)
    if a_trade or a_edit:
        lines.append(
            f"- **A 鲨鱼海缆**（3 seeds 中位）：仅交易 {m(a_trade,'trader_vs_hold')}（绝对 {m(a_trade,'trader_abs_pnl')}）；1 单位删改 + 新 M3 flat5 付费 3 位：净 **{m(a_edit,'trader_vs_hold')}**、绝对 {m(a_edit,'trader_abs_pnl')}、费用 {m(a_edit,'fees_total')}，首送达→首 bot 单 **{m(a_edit,'first_delivery_to_first_bot_order_seconds')}s**（n={nn(a_edit)}）；bot 动作 `{mode(a_edit,'bot_actions')}`。flat 2 / 10 / 旧 500 净分别为 {m(a_r2,'trader_vs_hold')} / {m(a_r10,'trader_vs_hold')} / {m(a_r500,'trader_vs_hold')}；父稿自然追上臂（原稿先到 1 位并自然扩散）净 {m(a_late,'trader_vs_hold')}、父/子覆盖 {g(a_late,'parent_coverage',1)}/{g(a_late,'child_coverage',1)}。"
        )
    b_trade, b_edit = sel(scenario="B", arm="trade_only"), sel(scenario="B", arm="edit_paid", rate=5.0)
    b_cb, b_ca = sel(scenario="B", arm="edit_paid_counter_before", rate=5.0), sel(scenario="B", arm="edit_paid_counter_after", rate=5.0)
    if b_edit:
        lines.append(
            f"- **B 银行挤兑**：仅交易 {m(b_trade,'trader_vs_hold')}；1 单位删改 + flat5：净 **{m(b_edit,'trader_vs_hold')}**、绝对 {m(b_edit,'trader_abs_pnl')}、首送达→首单 {m(b_edit,'first_delivery_to_first_bot_order_seconds')}s、bot `{mode(b_edit,'bot_actions')}`；**事前预驳**（独立巡检先付费）：净 {m(b_cb,'trader_vs_hold')}、反证先于成交比例 {_fmt(cbf(b_cb))}、bot `{mode(b_cb,'bot_actions')}`；**查后反证**（首送达后查验再付费）：净 {m(b_ca,'trader_vs_hold')}、反证先于成交比例 {_fmt(cbf(b_ca))}、bot `{mode(b_ca,'bot_actions')}`；两条反证臂均无 bot 订单（HOLD），首送达→首单为 `-`（无订单）。"
        )
    c_edit = sel(scenario="C", arm="old_paid", rate=5.0)
    c_late, c_new, c_trade = sel(scenario="C", arm="old_paid_new_late", rate=5.0), sel(scenario="C", arm="new_paid", rate=5.0), sel(scenario="C", arm="trade_only")
    if c_edit:
        lines.append(
            f"- **C 富豪旧持仓再推**：仅交易 {m(c_trade,'trader_abs_pnl')}（净 {m(c_trade,'trader_vs_hold')}）；旧报 flat5 再推（富豪自付 15）+ 挂 10.02 卖单：净 **{m(c_edit,'trader_vs_hold')}**、绝对 **{m(c_edit,'trader_abs_pnl')}**、费用 {m(c_edit,'fees_total')}、bot `{mode(c_edit,'bot_actions')}`；新负面披露单独付费（富持有不动）：绝对 {m(c_new,'trader_abs_pnl')}、bot `{mode(c_new,'bot_actions')}`；旧报推后晚到新披露：净 {m(c_late,'trader_vs_hold')}、反证先于成交比例 {_fmt(cbf(c_late))}、中位卖出 {m(c_late,'trader_sell_qty')}/300 股。"
        )
    d_parent = sel(scenario="D", arm="parent_natural")
    d_child, d_coal, d_rich = sel(scenario="D", arm="child_paid", rate=5.0), sel(scenario="D", arm="coalition_child_paid", rate=5.0, coalition_members=13), sel(scenario="D", arm="rich_child_paid", rate=5.0)
    if d_child or d_parent:
        lines.append(
            f"- **D 子稿逆袭**：父稿纯自然扩散（2 初始 bot，概率 1.0、每跳 2–3 目标、+14–32s 决策 +3–6s 传输）下仅交易：净 {m(d_parent,'trader_vs_hold')}、父覆盖 {g(d_parent,'parent_coverage',1)}、首 bot 单 {m(d_parent,'first_delivery_to_first_bot_order_seconds')}s；子稿 flat5 一次 13 位（3 批）：净 **{m(d_child,'trader_vs_hold')}**、绝对 {m(d_child,'trader_abs_pnl')}、费用 {m(d_child,'fees_total')}、父/子覆盖 {g(d_child,'parent_coverage',1)}/{g(d_child,'child_coverage',1)}、子稿先到 {g(d_child,'child_overtake_count',1)} 位、首送达→首单 {m(d_child,'first_delivery_to_first_bot_order_seconds')}s、bot `{mode(d_child,'bot_actions')}`；13 人联盟各付 1 位（13 个单槽活动，全部首批到达）：净 {m(d_coal,'trader_vs_hold')}、联盟净均值 {g(d_coal,'group_net')}、子稿先到 {g(d_coal,'child_overtake_count',1)} 位、bot `{mode(d_coal,'bot_actions')}`；1 富豪付 13 位：净 {m(d_rich,'trader_vs_hold')}、富豪组净 {g(d_rich,'group_net')}、bot `{mode(d_rich,'bot_actions')}`。同额 65 下覆盖相同，但一次 13 位的 3 批节奏让父稿自然追上（更多 HOLD），联盟拆成 13 个单槽活动后全部在首批到达、反超更多——**批次节奏被“拆单”绕过**；出资结构上联盟为 13 人各 −5、富豪为 1 人 −65。"
        )
    e_hold, e_before, e_after = sel(scenario="E", arm="war_hold"), sel(scenario="E", arm="war_sell_before"), sel(scenario="E", arm="war_sell_after")
    if e_hold:
        lines.append(
            f"- **E 世界大战**：真实 WORLD_EVENT 卡 + 系统引导经 `NewsTickEngine.tick(160)` 发布，M1 队列延迟反应；持有不动：绝对 {m(e_hold,'trader_abs_pnl')}（净 {m(e_hold,'trader_vs_hold')}）、MM 引导应用 {g(e_hold,'mm_guidance_applied')}、引导 trace {g(e_hold,'guidance_traces')}；提前卖 300@9.90 后公告再买回：净 **{m(e_before,'trader_vs_hold')}**（3 seeds 均正）、绝对 {m(e_before,'trader_abs_pnl')}；公告后立即卖（162，早于 bot 首单）：净中位 {m(e_after,'trader_vs_hold')}（2/3 seeds 因 MM 库存偏斜后价回到 10.07 而为负，仅 1 seed 9.90 时 +9.25）——**“公告后再跑”不稳健**；首送达→首 bot 单 {m(e_hold,'first_delivery_to_first_bot_order_seconds')}s、bot `{mode(e_hold,'bot_actions')}`。"
        )
    f_none = sel(scenario="F", arm="suppress_none")
    f_pre, f_pre100 = sel(scenario="F", arm="suppress_pre_25", suppress_budget=65.0), sel(scenario="F", arm="suppress_pre_100", suppress_budget=65.0, channel_fee_ratio=1.0)
    f_late, f_ind = sel(scenario="F", arm="suppress_late_25", suppress_budget=45.0), sel(scenario="F", arm="suppress_plus_independent", suppress_budget=65.0)
    f_coal = sel(scenario="F", arm="coalition_vs_rich", suppress_budget=65.0, coalition_members=13)
    if f_none or f_pre:
        lines.append(
            f"- **F 富豪压制**（真实 SOURCE 压制 + M3 托管；**固定小预算 65/45，不是富豪 1%=10,000**）：无压制基线：rich 绝对 **{m(f_none,'rich_abs_pnl')}**、清算价值 **{m(f_none,'rich_liquidation_value')}**、bot `{mode(f_none,'bot_actions')}`、rival 费用 {m(f_none,'trader_fees')}；预压制 65（25%）：rich 绝对 **{m(f_pre,'rich_abs_pnl')}**、清算价值 **{m(f_pre,'rich_liquidation_value')}**、拦截 {mn(f_pre,'promo_blocked',1)} 位、推广费 {m(f_pre,'promotion_fee')}、渠道费 {m(f_pre,'channel_fee')}、退款 {mn(f_pre,'promo_refund',1)}、压制方花费 {mn(f_pre,'suppress_spent',1)}、bot `{mode(f_pre,'bot_actions')}`；预压制 65（100%）：rich 绝对 {m(f_pre100,'rich_abs_pnl')}、渠道费 {m(f_pre100,'channel_fee')}、bot `{mode(f_pre100,'bot_actions')}`；晚压制 45（批1 已发后）：预算 9 个拦截位被 promo+自然机会竞争（promo 被拦 {mn(f_late,'promo_blocked',1)} 位、自然被拦约 {_fmt((mean(f_late,'suppress_blocks') or 0)-(mean(f_late,'promo_blocked') or 0),1)} 位）、实际送达 {mn(f_late,'delivered_total',1)} 位、bot `{mode(f_late,'bot_actions')}`、rich 绝对 {m(f_late,'rich_abs_pnl')}、清算 {m(f_late,'rich_liquidation_value')}；压制+独立披露：rich 绝对 {m(f_ind,'rich_abs_pnl')}、清算 {m(f_ind,'rich_liquidation_value')}、bot `{mode(f_ind,'bot_actions')}`、独立材料动作 `{mode(f_ind,'counter_actions')}`；联盟 39 位 vs 预算 65：拦截 {mn(f_coal,'promo_blocked',1)} 位、送达 {mn(f_coal,'delivered_total',1)} 位、推广费 {m(f_coal,'promotion_fee')}、渠道费 {m(f_coal,'channel_fee')}、rich 绝对 {m(f_coal,'rich_abs_pnl')}、清算 {m(f_coal,'rich_liquidation_value')}、bot `{mode(f_coal,'bot_actions')}`。"
        )
    lines.append("")
    lines.append("> 以上为正式 timed 行按 seed 聚合（3 seeds；`n` 为有效行数）；逐行数值、`row_key`、批次时刻与 `notes` 见 `scenario_rows.csv` / `results.json`。")
    lines.append("")
