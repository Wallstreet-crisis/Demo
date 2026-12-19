"""Design 28 / M4: real-room channel, defense-budget and conflict experiments.

Runs the current timed room (real HTTP routes, time-core queue, attention
cycles, M3 promotion/suppression escrow, real bot cohorts/orders/matching) for
the channel matrix, plus formula rows for the caste/budget defense matrix.

Usage:
    E:\\CondaEnvs\\ifrontier\\python.exe backend\\tools\\news_channel_experiments.py \
        --out 验收记录/信息渠道与市场注意力/experiments
"""
from __future__ import annotations

import argparse
import csv
import json
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

import pytest

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
TESTS = BACKEND / "tests"
for _path in (str(BACKEND / "src"), str(TESTS)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from news_time_legacy import ensure_default_legacy_timing  # noqa: E402
from news_time_support import NewsTimeHarness, TimedRoomEnv, t  # noqa: E402

from ifrontier.infra.sqlite import news as news_db  # noqa: E402
from ifrontier.infra.sqlite import news_economy as econ_db  # noqa: E402

DEFAULT_OUT = ROOT / "验收记录" / "信息渠道与市场注意力" / "experiments"
BOTS = ("bot:ret:1", "bot:ret:2", "bot:ret:3", "bot:inst:1", "bot:inst:2", "bot:inst:3")
DOWN_TEXT = "BREAKING: BLUEGOLD 主干线路中断，兑付暂停，市场预期恶化。"
UP_TEXT = "BREAKING: BLUEGOLD 主干线路正常，兑付正常，市场预期改善。"
PRICE = 5.0
BLOCK_FEE_RATIO = 0.25


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _write_csv(path: Path, rows: List[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        path.write_text("", encoding="utf-8-sig")
        return
    fields: List[str] = []
    seen: set[str] = set()
    for row in rows:
        for key in row:
            if key not in seen:
                seen.add(key)
                fields.append(key)
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def _configure(mp: pytest.MonkeyPatch) -> None:
    for key, value in {
        "IF_NEWS_TIMING_MODE": "timed",
        "IF_NEWS_ATTENTION_CYCLE_MIN": "10",
        "IF_NEWS_ATTENTION_CYCLE_MAX": "10",
        "IF_NEWS_ATTENTION_GROUPS_MIN": "1",
        "IF_NEWS_ATTENTION_GROUPS_MAX": "3",
        "IF_NEWS_NATURAL_FORWARD_PROBABILITY": "0",
        "IF_NEWS_PROMOTION_PRICE_PER_DELIVERY": str(int(PRICE)),
        "IF_NEWS_PROMOTE_FIRST_DELAY_MIN": "6",
        "IF_NEWS_PROMOTE_FIRST_DELAY_MAX": "6",
        "IF_NEWS_PROMOTE_BATCH_INTERVAL_MIN": "12",
        "IF_NEWS_PROMOTE_BATCH_INTERVAL_MAX": "12",
        "IF_NEWS_PROMOTE_BATCHES": "1",
        "IF_NEWS_BOT_REACTION_DELAY_MIN": "12",
        "IF_NEWS_BOT_REACTION_DELAY_MAX": "12",
        "IF_NEWS_SUPPRESSION_BLOCKED_PROMO_FEE_RATIO": str(BLOCK_FEE_RATIO),
        "IF_NEWS_SUPPRESSION_DEFAULT_TTL_SECONDS": "120",
    }.items():
        mp.setenv(key, value)


def _promote(h: NewsTimeHarness, actor: str, variant: str, targets: Iterable[str], key: str) -> Dict[str, Any]:
    quote = h.env.request(
        "POST",
        "/news/economy/promotions/quote",
        room=h.room,
        actor=actor,
        json={"variant_id": variant, "recipient_ids": list(targets)},
    ).json()
    return h.env.request(
        "POST",
        "/news/economy/promotions",
        room=h.room,
        actor=actor,
        headers={"Idempotency-Key": key},
        json={"variant_id": variant, "recipient_ids": list(targets), "quote_id": quote["quote_id"]},
    ).json()


def _suppress(h: NewsTimeHarness, actor: str, card_id: str, budget: float, key: str) -> Dict[str, Any]:
    quote = h.env.request(
        "POST",
        "/news/economy/suppressions/quote",
        room=h.room,
        actor=actor,
        json={"buyer_id": actor, "scope": "SOURCE", "source_group": card_id, "budget_cash": budget},
    ).json()
    return h.env.request(
        "POST",
        "/news/economy/suppressions",
        room=h.room,
        actor=actor,
        headers={"Idempotency-Key": key},
        json={
            "buyer_id": actor,
            "scope": "SOURCE",
            "source_group": card_id,
            "budget_cash": budget,
            "quote_id": quote["quote_id"],
        },
    ).json()


def _forward(h: NewsTimeHarness, actor: str, variant: str, targets: Iterable[str], key: str) -> Dict[str, Any]:
    return h.env.request(
        "POST",
        "/news/forward",
        room=h.room,
        actor=actor,
        headers={"Idempotency-Key": key},
        json={"variant_id": variant, "to_player_ids": list(targets), "request_key": key},
    ).json()


def _advance(h: NewsTimeHarness, seconds: Iterable[int]) -> None:
    for at in seconds:
        h.set_clock(t(at))
        h.tick_at(t(at), limit=800)


def _count(h: NewsTimeHarness, sql: str, params: Iterable[Any] = ()) -> int:
    rows = h.query(sql, tuple(params))
    return int(rows[0]["c"]) if rows else 0


def _latency_seconds(h: NewsTimeHarness, variants: List[str], column: str) -> Optional[float]:
    out: List[float] = []
    for variant in variants:
        rows = h.query(
            f"SELECT first_delivered_at, {column} AS ts FROM news_receipt_ledger "
            "WHERE variant_id = ? AND user_id LIKE 'bot:%' AND {column} IS NOT NULL".format(column=column),
            (variant,),
        )
        for row in rows:
            if row.get("first_delivered_at") and row.get("ts"):
                a = datetime.fromisoformat(str(row["first_delivered_at"]))
                b = datetime.fromisoformat(str(row["ts"]))
                out.append((b - a).total_seconds())
    return min(out) if out else None


def _metrics(
    h: NewsTimeHarness,
    *,
    variants: List[str],
    attacker: str,
    defender: str,
    cash_before: Dict[str, float],
) -> Dict[str, Any]:
    marks = ",".join("?" for _ in variants)
    deliveries = 0
    for variant in variants:
        deliveries += _count(
            h,
            "SELECT COUNT(*) AS c FROM news_deliveries WHERE variant_id = ? AND to_player_id LIKE 'bot:%'",
            (variant,),
        )
        if False:  # pragma: no cover - keep placeholders explicit
            pass
    reads = _count(
        h,
        f"SELECT COUNT(*) AS c FROM news_receipt_ledger WHERE variant_id IN ({marks}) "
        "AND user_id LIKE 'bot:%' AND first_read_at IS NOT NULL",
        variants,
    )
    judged = _count(
        h,
        f"SELECT COUNT(*) AS c FROM news_receipt_ledger WHERE variant_id IN ({marks}) "
        "AND user_id LIKE 'bot:%' AND first_judged_at IS NOT NULL",
        variants,
    )
    orders = _count(h, "SELECT COUNT(*) AS c FROM orders WHERE account_id LIKE 'bot:%'")
    fills = _count(
        h,
        "SELECT COUNT(*) AS c FROM orders WHERE account_id LIKE 'bot:%' AND status = 'FILLED'",
    )
    traces = _count(
        h,
        f"SELECT COUNT(*) AS c FROM market_reaction_traces WHERE variant_id IN ({marks}) AND role='trader'",
        variants,
    )
    suppression = {}
    try:
        rows = h.query(
            "SELECT COALESCE(SUM(reserved_cents),0) AS reserved_cents, "
            "COALESCE(SUM(spent_cents),0) AS spent_cents, "
            "COALESCE(SUM(refunded_cents),0) AS refunded_cents, "
            "COALESCE(MIN(unit_price_cents),1) AS unit_price_cents "
            "FROM news_economy_suppressions"
        )
        suppression = dict(rows[0]) if rows else {}
    except Exception:
        suppression = {}
    return {
        "deliveries_to_bots": deliveries,
        "effective_receipts": _count(
            h,
            f"SELECT COUNT(*) AS c FROM news_receipt_ledger WHERE variant_id IN ({marks}) AND user_id LIKE 'bot:%'",
            variants,
        ),
        "read_bots": reads,
        "judged_bots": judged,
        "traces": traces,
        "bot_orders": orders,
        "bot_fills": fills,
        "first_read_latency_s": _latency_seconds(h, variants, "first_read_at"),
        "first_judged_latency_s": _latency_seconds(h, variants, "first_judged_at"),
        "attacker_cash_delta": round(h.cash(attacker) - cash_before.get(attacker, 0.0), 4),
        "defender_cash_delta": round(h.cash(defender) - cash_before.get(defender, 0.0), 4),
        "suppression_reserved_cents": suppression.get("reserved_cents", 0),
        "suppression_spent_cents": suppression.get("spent_cents", 0),
        "suppression_refunded_cents": suppression.get("refunded_cents", 0),
        "suppression_blocked": (
            int(suppression.get("spent_cents", 0)) // int(suppression.get("unit_price_cents", 1) or 1)
        ),
    }


def _scenario(
    env: TimedRoomEnv,
    *,
    tag: str,
    channel: str,
    actors: Dict[str, float],
    suppression_budget: float = 65.0,
) -> Dict[str, Any]:
    room = env.create_room(tag=f"exp-{tag}", presence=False)
    env.setup_players(room, actors)
    h = NewsTimeHarness(env, room)
    h.set_clock(t(0))
    with env.room_scope(room):
        econ_db.ensure_schema()
        econ_db.ensure_system_accounts()
    attacker = "user:alice"
    defender = "user:bob"
    cash_before = {attacker: h.cash(attacker), defender: h.cash(defender)}
    card, first = h.create_material(
        actor="alice", at=t(0), symbol="BLUEGOLD", text=DOWN_TEXT, direction="DOWN"
    )
    variants = [first]
    extra: Dict[str, Any] = {}
    if channel == "free_public":
        resp = h.env.request(
            "POST",
            "/news/broadcast",
            room=room,
            actor=attacker,
            json={
                "variant_id": first,
                "actor_id": attacker,
                "channel": "GLOBAL_MANDATORY",
                "visibility_level": "NORMAL",
                "limit_users": 5000,
            },
        ).json()
        extra["broadcast_delivered"] = resp.get("delivered")
        _advance(h, (6, 16, 30, 70))
    elif channel in {"stranger_private", "contact_private"}:
        if channel == "contact_private":
            with env.room_scope(room):
                for bot in BOTS:
                    news_db.create_user(bot)
                    news_db.follow(bot, attacker)
        _forward(h, attacker, first, BOTS, f"{tag}-forward")
        _advance(h, (6, 16, 40, 70))
    elif channel in {"paid_promotion", "paid_plus_suppression"}:
        if channel == "paid_plus_suppression":
            # Defender first reads the material (legitimate read right for a
            # SOURCE-scope suppression), then reserves the configured budget.
            h.deliver(first, defender, at=t(0), from_actor=attacker, reason="PRIVATE_SHARE")
            sup = _suppress(h, defender, card, float(suppression_budget), f"{tag}-suppress")
            extra["suppression_id"] = sup.get("suppression_id")
            extra["suppression_budget_cash"] = float(suppression_budget)
        promotion = _promote(h, attacker, first, BOTS, f"{tag}-promo")
        extra["promotion_id"] = promotion.get("promotion_id")
        _advance(h, (6, 18, 40, 70))
    elif channel == "counter_evidence":
        second = h.create_variant(
            card,
            actor="alice",
            at=t(5),
            parent_variant_id=first,
            text=UP_TEXT,
            direction="UP",
        )
        variants.append(second)
        _promote(h, attacker, first, BOTS, f"{tag}-promo-down")
        _promote(h, attacker, second, BOTS, f"{tag}-promo-up")
        _advance(h, (6, 18, 40, 70))
    elif channel == "coalition_budget_65":
        # 13 low-caste attackers (one source each) vs a 65 cash defense budget
        # split as 5 per source (13 SOURCE suppressions); each attacker promotes
        # its source to the 6 default bot cohorts = 78 targeted deliveries.
        # Expected: 13 blocked (floor(5/5)=1 per source), 65 delivered.
        defenders = 13
        extra["attackers"] = defenders
        extra["defense_budget_cash"] = 65.0
        extra["per_source_budget_cash"] = 5.0
        variants = [first]
        for i in range(1, defenders):
            extra_card, extra_variant = h.create_material(
                actor="alice", at=t(0), symbol="BLUEGOLD", text=DOWN_TEXT + f" #{i}", direction="DOWN"
            )
            variants.append(extra_variant)
        for idx, variant in enumerate(variants):
            h.deliver(variant, defender, at=t(0), from_actor=attacker, reason="PRIVATE_SHARE")
            source = h.query(
                "SELECT card_id FROM news WHERE variant_id = ? LIMIT 1", (variant,)
            )[0]["card_id"]
            sup = _suppress(h, defender, source, 5.0, f"{tag}-sup-{idx}")
            extra.setdefault("suppression_ids", []).append(sup.get("suppression_id"))
            _promote(h, attacker, variant, BOTS, f"{tag}-promo-{idx}")
        # Slow institution cohorts can be scheduled up to ~55s after the 6s
        # delivery (due ~61s); tick through 130s so a task claimed by a bounded
        # tick is not left CLAIMED at the measurement point.
        _advance(h, (6, 18, 40, 70, 100, 130))
        extra["reaction_task_statuses"] = {
            str(row["status"]): int(row["c"])
            for row in h.query(
                "SELECT status, COUNT(*) AS c FROM news_time_tasks "
                "WHERE kind = 'NEWS_REACTION_BOT_DELIVERY' GROUP BY status"
            )
        }
        extra["claimed_reactions"] = [
            dict(row)
            for row in h.query(
                "SELECT task_id, status, due_at, claimed_at, attempts, payload_json "
                "FROM news_time_tasks WHERE kind = 'NEWS_REACTION_BOT_DELIVERY' AND status = 'CLAIMED'"
            )
        ]
    else:
        raise ValueError(f"unknown channel {channel}")
    row = {"scenario": tag, "channel": channel, **extra}
    row.update(_metrics(h, variants=variants, attacker=attacker, defender=defender, cash_before=cash_before))
    return row


def _budget_rows() -> List[Dict[str, Any]]:
    budget_cases = [
        ("fixed_65", 65.0, 50_000.0),
        ("fixed_500", 500.0, 200_000.0),
        ("0.1pct_50k", 50_000.0 * 0.001, 50_000.0),
        ("1pct_200k", 200_000.0 * 0.01, 200_000.0),
        ("5pct_1m", 1_000_000.0 * 0.05, 1_000_000.0),
    ]
    rows: List[Dict[str, Any]] = []
    for name, budget, asset in budget_cases:
        for attackers in (1, 3, 5, 10, 13):
            deliveries = attackers * len(BOTS)
            max_blocks = int(budget // PRICE)
            blocked = min(deliveries, max_blocks)
            uncovered = deliveries - blocked
            blocked_fee = round(blocked * PRICE * BLOCK_FEE_RATIO, 4)
            attacker_nominal = round(deliveries * PRICE, 4)
            attacker_net_cost = round(uncovered * PRICE + blocked_fee, 4)
            attacker_full_fee = round(deliveries * PRICE, 4)
            rows.append(
                {
                    "budget_case": name,
                    "defender_asset": asset,
                    "defense_budget_cash": budget,
                    "budget_pct_of_asset": round(budget / asset * 100.0, 3),
                    "attackers": attackers,
                    "targeted_deliveries": deliveries,
                    "max_blocks_by_budget": max_blocks,
                    "blocked": blocked,
                    "uncovered": uncovered,
                    "coverage_pct": round(blocked / deliveries * 100.0, 1),
                    "defender_spent_cash": round(blocked * PRICE, 4),
                    "attacker_nominal_cash": attacker_nominal,
                    "attacker_blocked_fee_cash_25pct": blocked_fee,
                    "attacker_net_cost_25pct": attacker_net_cost,
                    "attacker_net_cost_100pct": attacker_full_fee,
                    "all_blocked": blocked == deliveries,
                    "mode": "formula",
                }
            )
    return rows


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--only", default="")
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    ensure_default_legacy_timing()
    mp = pytest.MonkeyPatch()
    _configure(mp)
    tmp = Path(tempfile.mkdtemp(prefix="ifrontier-news-exp-"))
    env = TimedRoomEnv(tmp, mp)
    actors = {"user:alice": 1_000_000.0, "user:bob": 1_000_000.0, "host": 100_000.0}
    channel_rows: List[Dict[str, Any]] = []
    try:
        only = {x.strip() for x in str(args.only or "").split(",") if x.strip()}
        for channel in (
            "free_public",
            "stranger_private",
            "contact_private",
            "paid_promotion",
            "paid_plus_suppression",
            "counter_evidence",
            "coalition_budget_65",
        ):
            if only and channel not in only:
                continue
            budgets = (10.0, 65.0) if channel == "paid_plus_suppression" else (None,)
            for budget in budgets:
                suffix = f"-{int(budget)}" if budget is not None else "-1"
                row = _scenario(
                    env,
                    tag=f"{channel}{suffix}",
                    channel=channel,
                    actors=actors,
                    suppression_budget=float(budget) if budget is not None else 65.0,
                )
                channel_rows.append(row)
                print(json.dumps(row, ensure_ascii=False), flush=True)
    finally:
        try:
            env.teardown()
        except Exception:
            pass
        mp.undo()
        shutil.rmtree(tmp, ignore_errors=True)
    budget_rows = _budget_rows()
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "code_head": "working-tree",
        "price_per_delivery_cash": PRICE,
        "blocked_promo_fee_ratio": BLOCK_FEE_RATIO,
        "note": (
            "Channel rows are real isolated timed rooms (6 default bot cohorts, real queue/"
            "attention/orders/matching/ledger). Budget rows are deterministic formula rows under "
            "the current flat price and suppression escrow rules; blocked = min(deliveries, "
            "floor(budget/price)); attacker pays 25% channel fee on blocked deliveries (100% arm shown)."
        ),
        "channels": channel_rows,
        "defense_budget": budget_rows,
    }
    (out / "results.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    _write_csv(out / "channel_matrix.csv", channel_rows)
    _write_csv(out / "budget_defense_matrix.csv", budget_rows)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
