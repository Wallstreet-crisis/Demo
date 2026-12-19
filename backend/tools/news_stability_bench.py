"""Design 28 / M6: bounded-query and tick benchmark on a 10k-receipt room.

Seeds one isolated timed room with 10,000 unread bot receipts/deliveries/news
fixtures (bulk fixture rows; this is a query-cost benchmark, not a business
path), then measures the receiver-attention candidate query, group selection,
reader-context build, receipt lookup, tick dispatch and DB size.

Usage:
    E:\\CondaEnvs\\ifrontier\\python.exe backend\\tools\\news_stability_bench.py \
        --out 验收记录/信息渠道与市场注意力/experiments
"""
from __future__ import annotations

import argparse
import cProfile
import io
import json
import pstats
import statistics
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path
from typing import Any, Dict, List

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
from ifrontier.infra.sqlite import news_flow as flow_db  # noqa: E402
from ifrontier.services import news_attention, news_reader_context, news_time  # noqa: E402
from ifrontier.services.news_flow_stats import first_effective_receipt  # noqa: E402

DEFAULT_OUT = ROOT / "验收记录" / "信息渠道与市场注意力" / "experiments"
BOT = "bot:ret:1"
N = 10_000


def _seed(conn, n: int) -> None:
    now = t(0).isoformat()
    news_rows = []
    delivery_rows = []
    receipt_rows = []
    for i in range(n):
        vid = f"bench-v-{i}"
        card = f"bench-c-{i}"
        did = f"bench-del-{i}"
        news_rows.append((card, vid, "MAJOR_EVENT", f"benchmark material {i}", '["BLUEGOLD"]', now, now, "user:bench"))
        delivery_rows.append((did, card, vid, BOT, "user:bench", "NORMAL", "PRIVATE_SHARE", now, 0))
        receipt_rows.append(
            (
                BOT,
                vid,
                vid,
                card,
                did,
                now,
                "PRIVATE",
                "user:bench",
                1,
                now,
                did,
                None,
                None,
                None,
                "STRANGER_PRIVATE",
                now,
                None,
                None,
                now,
                now,
            )
        )
    with conn:
        conn.executemany(
            "INSERT OR REPLACE INTO news(card_id, variant_id, kind, text, symbols_json, published_at, created_at, author_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            news_rows,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO news_deliveries(delivery_id, card_id, variant_id, to_player_id, from_actor_id, "
            "visibility_level, delivery_reason, delivered_at, is_read) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            delivery_rows,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO news_receipt_ledger(user_id, variant_id, root_variant_id, source_group, "
            "first_delivery_id, first_delivered_at, first_channel, first_from_actor, mention_count, last_mentioned_at, "
            "last_delivery_id, first_edge_id, natural_opportunity_id, natural_opportunity_status, "
            "first_exposure_kind, first_exposure_at, first_read_at, first_judged_at, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            receipt_rows,
        )


def _stats(samples: List[float]) -> Dict[str, float]:
    ordered = sorted(samples)
    if not ordered:
        return {"n": 0, "p50_ms": 0.0, "p95_ms": 0.0, "max_ms": 0.0, "mean_ms": 0.0}
    p95 = ordered[min(len(ordered) - 1, max(0, int(round(0.95 * (len(ordered) - 1)))))]
    return {
        "n": len(ordered),
        "p50_ms": round(statistics.median(ordered) * 1000, 3),
        "p95_ms": round(p95 * 1000, 3),
        "max_ms": round(max(ordered) * 1000, 3),
        "mean_ms": round(statistics.fmean(ordered) * 1000, 3),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--rows", type=int, default=N)
    parser.add_argument("--label", default="")
    parser.add_argument("--profile-reader", action="store_true")
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    n = max(100, int(args.rows))
    ensure_default_legacy_timing()
    mp = pytest.MonkeyPatch()
    for key, value in {
        "IF_NEWS_TIMING_MODE": "timed",
        "IF_NEWS_ATTENTION_CYCLE_MIN": "10",
        "IF_NEWS_ATTENTION_CYCLE_MAX": "10",
        "IF_NEWS_ATTENTION_GROUPS_MIN": "1",
        "IF_NEWS_ATTENTION_GROUPS_MAX": "3",
        "IF_NEWS_NATURAL_FORWARD_PROBABILITY": "0",
    }.items():
        mp.setenv(key, value)
    tmp = Path(tempfile.mkdtemp(prefix="ifrontier-bench-"))
    env = TimedRoomEnv(tmp, mp)
    try:
        room = env.create_room(tag="bench-scale", presence=False)
        env.setup_players(room, {"user:alice": 100_000.0, "host": 100_000.0})
        h = NewsTimeHarness(env, room)
        h.set_clock(t(0))
        with env.room_scope(room):
            news_db.init_news_schema() if hasattr(news_db, "init_news_schema") else None
            flow_db.ensure_schema()
            conn = flow_db.get_connection()
            db_file = None
            try:
                db_file = next((row["file"] for row in conn.execute("PRAGMA database_list").fetchall() if row["name"] == "main"), None)
            except Exception:
                pass
            size_before = Path(db_file).stat().st_size if db_file and Path(db_file).exists() else 0
            _seed(conn, n)
            conn.commit()
            size_after = Path(db_file).stat().st_size if db_file and Path(db_file).exists() else 0
            candidate_sql = (
                "EXPLAIN QUERY PLAN SELECT r.user_id, r.variant_id, r.source_group, r.first_delivery_id, "
                "r.first_delivered_at, r.first_exposure_kind, r.first_read_at, r.first_judged_at, "
                "d.delivery_id, d.from_actor_id, d.delivery_reason, d.delivered_at, "
                "n.card_id, n.symbols_json "
                "FROM news_receipt_ledger r "
                "JOIN news_deliveries d ON d.delivery_id = r.first_delivery_id "
                "JOIN news n ON n.variant_id = r.variant_id "
                "WHERE r.user_id = ? AND r.first_read_at IS NULL AND r.first_judged_at IS NULL "
                "ORDER BY r.first_delivered_at ASC, r.variant_id ASC LIMIT ?"
            )
            plan = [str(r[-1]) for r in conn.execute(candidate_sql, (BOT, 200)).fetchall()]

            # 1) Candidate query (attention cycle)
            samples: List[float] = []
            tracemalloc.start()
            candidates: List[Dict[str, Any]] = []
            for _ in range(25):
                started = time.perf_counter()
                candidates = news_attention._load_candidates(BOT, limit=200)
                samples.append(time.perf_counter() - started)
            current_mem, peak_mem = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            candidate_stats = _stats(samples)

            # 2) Grouping/selection
            samples = []
            groups = news_attention._group_candidates(candidates)
            for i in range(25):
                started = time.perf_counter()
                news_attention._select_groups(BOT, 12345 + i, groups)
                samples.append(time.perf_counter() - started)
            select_stats = _stats(samples)

            # 3) Receipt lookup
            samples = []
            for i in range(100):
                started = time.perf_counter()
                first_effective_receipt(BOT, f"bench-v-{i}")
                samples.append(time.perf_counter() - started)
            receipt_stats = _stats(samples)

            # 4) Reader context (bounded)
            started = time.perf_counter()
            profile_text: List[str] = []
            if args.profile_reader:
                profiler = cProfile.Profile()
                profiler.enable()
                ctx = news_reader_context.build_reader_context(BOT, now=t(0))
                profiler.disable()
                stream = io.StringIO()
                pstats.Stats(profiler, stream=stream).sort_stats("cumulative").print_stats(14)
                profile_text = stream.getvalue().splitlines()[:30]
            else:
                ctx = news_reader_context.build_reader_context(BOT, now=t(0))
            reader_ms = round((time.perf_counter() - started) * 1000, 3)

            # 5) Tick dispatch with 200 due non-cohort attention tasks
            for i in range(200):
                news_time.enqueue_task(
                    kind="NEWS_ATTENTION_CYCLE",
                    dedupe_key=f"bench-cycle:{i}",
                    due_at=t(0),
                    payload={"account_id": f"bot:dummy:{i}", "cycle_bucket": 0},
                    now=t(0),
                    target_id=f"bot:dummy:{i}",
                )
            samples = []
            for _ in range(8):
                started = time.perf_counter()
                h.tick_at(t(0), limit=40)
                samples.append(time.perf_counter() - started)
            tick_stats = _stats(samples)

            result = {
                "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "scale": {"seeded_unread_receipts": n, "db_size_before_bytes": size_before, "db_size_after_bytes": size_after},
                "candidate_query": {
                    **candidate_stats,
                    "rows_returned": len(candidates),
                    "limit": 200,
                    "query_plan": plan,
                    "tracemalloc_current_bytes": current_mem,
                    "tracemalloc_peak_bytes": peak_mem,
                },
                "group_selection": {**select_stats, "groups": len(groups)},
                "receipt_lookup": receipt_stats,
                "reader_context": {
                    "ms": reader_ms,
                    "tokens_used": ctx["tokens_used"],
                    "token_budget": ctx["token_budget"],
                    "materials": len(ctx.get("materials") or []),
                    "profile": profile_text,
                },
                "tick_dispatch_200_tasks": tick_stats,
                "note": (
                    "Bulk fixture rows are for query-cost measurement only; tick uses 200 due "
                    "NEWS_ATTENTION_CYCLE tasks targeting non-cohort accounts; not a business-path benchmark."
                ),
            }
        suffix = f"_{args.label}" if args.label else ""
        (out / f"stability_bench{suffix}.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        lines = [
            "# Stability / bounded-query benchmark",
            "",
            f"- seeded unread receipts: {n}; DB size: {size_before} → {size_after} bytes",
            f"- candidate query (limit 200): {candidate_stats}",
            f"- query plan: {plan}",
            f"- group selection: {select_stats}; groups={len(groups)}",
            f"- receipt lookup: {receipt_stats}",
            f"- reader context: {reader_ms} ms; tokens={ctx['tokens_used']}/{ctx['token_budget']}; materials={len(ctx.get('materials') or [])}",
            f"- tick dispatch (200 due tasks): {tick_stats}",
        ]
        (out / f"stability_bench{suffix}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    finally:
        try:
            env.teardown()
        except Exception:
            pass
        mp.undo()
        import shutil

        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
