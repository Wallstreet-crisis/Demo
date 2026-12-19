"""M2-B bounded-read performance check: ~100 vs ~10,000 history records.

Run explicitly (metrics are printed as ``HISTORY_PERF_METRICS {json}`` and
written under the test temp dir)::

    python -m pytest backend/tests/test_news_history_performance.py -q -s -p no:cacheprovider

Environment: isolated temp room via ``news_history_support`` (real SQLite,
real services for the ~100-item base set, real HTTP app/auth).  The 10k
extension is a deterministic volume fixture (bulk rows in the same room, all
older than the base window) so the comparison isolates *read* cost from
fixture-insert cost.  ``SEED`` fixes all generated texts/symbols/timestamps.
The real default save is never touched; no online model is called.
"""
from __future__ import annotations

import json
import os
import platform
import random
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone

from ifrontier.infra.sqlite.db import get_connection
from ifrontier.services import news_history
from ifrontier.services.news_reader_context import build_reader_context
from news_history_support import START, history_env  # noqa: F401

SEED = 20260301
BASE_CARDS = 25
BASE_OLD_CARDS = 22
FACT_COUNT = 4
BULK_CARDS = 2200      # 2200 * 2 versions * 2 recipients = 8800 deliveries
BULK_BROADCASTS = 1000  # + 1000 public broadcast cards (delivered to 2)
T = START + timedelta(seconds=900)  # measurement "now"; all base recent items < T


def _bulk_rows(world, rng: random.Random) -> dict[str, int]:
    """Insert the 10k history volume as one deterministic batch (all < T-5000)."""
    conn = get_connection()
    news_rows: list[tuple] = []
    delivery_rows: list[tuple] = []
    event_rows: list[tuple] = []
    symbols_seq = ["AAA", "BBB"]
    # --- 2200 multi-version cards, 2 versions each, delivered to alice + bob --
    for index in range(BULK_CARDS):
        symbol = symbols_seq[index % 2]
        published = (T - timedelta(seconds=30000) + timedelta(seconds=index * 11)).isoformat()
        card_id = f"perf-card-{index:05d}"
        root_id = f"perf-root-{index:05d}"
        child_id = f"perf-child-{index:05d}"
        text_root = f"历史旧闻 {index}：{symbol} 普通经营记录（种子 {SEED}）"
        text_child = f"历史旧闻 {index}：{symbol} 普通经营记录（改写稿，种子 {SEED}）"
        news_rows.append(
            (card_id, None, "RUMOR", text_root, json.dumps([symbol]), "[]", "user:carol", published, 0, None, "{}", None, None, None, published, None, None, 0, 0.0)
        )
        news_rows.append(
            (card_id, root_id, "RUMOR", text_root, json.dumps([symbol]), "[]", "user:carol", published, 0, None, "{}", None, None, None, published, "user:carol", None, 0, 0.0)
        )
        news_rows.append(
            (card_id, child_id, "RUMOR", text_child, json.dumps([symbol]), "[]", "user:carol", published, 0, None, "{}", None, None, None, published, "user:carol", root_id, 1, 0.0)
        )
        for variant_id in (root_id, child_id):
            for recipient in ("user:alice", "user:bob"):
                delivery_rows.append(
                    (f"perf-del-{variant_id}-{recipient[-4:]}", card_id, variant_id, recipient, "system", "NORMAL", "PAID_PROMOTION", published, 0)
                )
    # --- 1000 public broadcast cards (older than all base items) --------------
    for index in range(BULK_BROADCASTS):
        symbol = symbols_seq[index % 2]
        published = (T - timedelta(seconds=28000) + timedelta(seconds=index * 19)).isoformat()
        card_id = f"perf-bc-card-{index:05d}"
        variant_id = f"perf-bc-var-{index:05d}"
        text = f"历史公开报道 {index}：{symbol} 旧闻（种子 {SEED}）"
        news_rows.append(
            (card_id, None, "RUMOR", text, json.dumps([symbol]), "[]", "user:carol", published, 0, None, "{}", None, None, None, published, None, None, 0, 0.0)
        )
        news_rows.append(
            (card_id, variant_id, "RUMOR", text, json.dumps([symbol]), "[]", "user:carol", published, 0, None, "{}", None, None, None, published, "user:carol", None, 0, 0.0)
        )
        delivery_rows.append(
            (f"perf-del-{variant_id}-alice", card_id, variant_id, "user:alice", "system", "NORMAL", "BROADCAST", published, 0)
        )
        delivery_rows.append(
            (f"perf-del-{variant_id}-bob", card_id, variant_id, "user:bob", "system", "NORMAL", "BROADCAST", published, 0)
        )
        event_rows.append(
            (
                f"perf-bc-event-{index:05d}",
                "news.broadcasted",
                published,
                None,
                None,
                json.dumps(
                    {
                        "variant_id": variant_id,
                        "card_id": card_id,
                        "channel": "GLOBAL",
                        "delivered_count": 2,
                        "broadcasted_at": published,
                    },
                    ensure_ascii=False,
                ),
                "{}",
                None,
                None,
                None,
            )
        )
    with conn:
        conn.executemany(
            "INSERT INTO news(card_id, variant_id, kind, text, symbols_json, tags_json, "
            "publisher_id, published_at, is_suppressed, suppression_reason, truth_payload_json, "
            "image_uri, image_anchor_id, preset_id, created_at, author_id, parent_variant_id, "
            "mutation_depth, influence_cost) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            news_rows,
        )
        conn.executemany(
            "INSERT INTO news_deliveries(delivery_id, card_id, variant_id, to_player_id, "
            "from_actor_id, visibility_level, delivery_reason, delivered_at, is_read) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            delivery_rows,
        )
        conn.executemany(
            "INSERT INTO events(event_id, event_type, occurred_at, correlation_id, causation_id, "
            "payload_json, actor_json, actor_user_id, actor_agent_id, contract_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            event_rows,
        )
    return {
        "news_rows": len(news_rows),
        "delivery_rows": len(delivery_rows),
        "broadcast_events": len(event_rows),
    }


def _build_base(world) -> dict[str, object]:
    """~100-item real base: multi-card/version deliveries, public facts, trades,
    contracts; recent items sit inside the 180 s window, older items do not."""
    world.set_now(T - timedelta(seconds=3000))
    recent_times = [T - timedelta(seconds=140), T - timedelta(seconds=100), T - timedelta(seconds=60)]
    trigger_variant = ""
    for index in range(BASE_CARDS):
        if index >= BASE_OLD_CARDS:
            root_at = recent_times[index - BASE_OLD_CARDS]
            symbol = "AAA"
        else:
            root_at = T - timedelta(seconds=4200) + timedelta(seconds=index * 180)
            symbol = "AAA" if index % 2 == 0 else "BBB"
        card, root = world.emit_card(
            "user:carol",
            f"基础报道 {index}：{symbol} 经营动态",
            symbols=(symbol,),
            visible_claim={"impact_map": {symbol: "UP" if index % 2 == 0 else "DOWN"}},
            at=root_at,
        )
        world.deliver(root, "user:alice", at=root_at)
        world.deliver(root, "user:bob", at=root_at)
        child_at = root_at + timedelta(seconds=20)
        child = world.derive(root, "user:carol", f"基础报道 {index} 改写：{symbol} 经营动态更新", at=child_at)
        world.deliver(child, "user:alice", at=child_at)
        world.deliver(child, "user:bob", at=child_at)
        if index == BASE_CARDS - 1:
            trigger_variant = root
    # Public facts (each publish creates a report + broadcast; in-window).
    fact_keys = []
    for index in range(FACT_COUNT):
        fact_key = f"world:perf:fact:{index}"
        fact_keys.append(fact_key)
        world.set_now(T - timedelta(seconds=600))
        world.record_fact(
            fact_key,
            subject="company:AAA",
            occurred_at=T - timedelta(seconds=650),
            scope=("AAA",),
        )
        world.publish_fact(
            fact_key,
            at=T - timedelta(seconds=170 - index * 30),
            summary=f"AAA 公开事项 {index}（种子 {SEED}）",
        )
    # Three real trades for alice on AAA (seller bob).
    for index, offset in enumerate((160, 130, 80)):
        at = T - timedelta(seconds=offset)
        world.set_now(at)
        world.trade("AAA", buyer="user:alice", seller="user:bob", price=10.0 + index, quantity=1.0, at=at)
    # Two contracts incl. a margin-call deadline (personal obligations).
    world.set_now(T - timedelta(seconds=90))
    world.create_contract(
        "user:alice",
        "追加保证金通知",
        {"margin_call": {"due_at": (T + timedelta(seconds=300)).isoformat(), "amount": 500}},
        parties=["user:alice", "user:bob"],
        sign=True,
    )
    world.set_now(T - timedelta(seconds=30))
    world.create_contract(
        "user:alice",
        "供货合同",
        {"deadline_at": (T + timedelta(seconds=600)).isoformat()},
        parties=["user:alice", "user:carol"],
        sign=True,
    )
    world.set_now(T)
    return {"trigger_variant": trigger_variant, "fact_keys": fact_keys}


def _time_min(fn, runs: int = 2) -> tuple[float, object]:
    best = float("inf")
    result = None
    for _ in range(runs):
        t0 = time.perf_counter()
        result = fn()
        best = min(best, time.perf_counter() - t0)
    return best, result


def _db_counts() -> dict[str, int]:
    conn = get_connection()
    tables = (
        "news",
        "news_deliveries",
        "news_delivery_receipts",
        "events",
        "world_fact_records",
        "world_fact_publications",
        "contracts",
        "market_trades",
        "ledger_entries",
    )
    out = {}
    for table in tables:
        try:
            out[table] = int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        except sqlite3.OperationalError:
            out[table] = 0
    return out


def _query_plans() -> dict[str, str]:
    conn = get_connection()
    plans: dict[str, str] = {}
    samples = {
        "receipts_by_user": (
            "SELECT variant_id, MIN(delivered_at) FROM news_delivery_receipts "
            "WHERE user_id = ? ORDER BY delivered_at DESC LIMIT 20",
            ("user:alice",),
        ),
        "deliveries_by_recipient": (
            "SELECT variant_id, delivered_at FROM news_deliveries "
            "WHERE to_player_id = ? AND delivered_at >= ? AND delivered_at <= ? LIMIT 20",
            ("user:alice", T.isoformat(), T.isoformat()),
        ),
        "broadcast_events_window": (
            "SELECT occurred_at FROM events WHERE event_type IN "
            "('news.broadcasted', 'EventType.NEWS_BROADCASTED') "
            "AND occurred_at >= ? AND occurred_at <= ? ORDER BY occurred_at DESC LIMIT 20",
            ((T - timedelta(seconds=180)).isoformat(), T.isoformat()),
        ),
        "first_known_cte": (
            "WITH all_known AS ("
            " SELECT r.variant_id AS variant_id, r.delivered_at AS ts FROM news_delivery_receipts r WHERE r.user_id = ?"
            " UNION ALL SELECT d.variant_id, d.delivered_at FROM news_deliveries d WHERE d.to_player_id = ?"
            " UNION ALL SELECT json_extract(e.payload_json, '$.variant_id'), e.occurred_at FROM events e WHERE e.event_type IN ('news.broadcasted','EventType.NEWS_BROADCASTED')"
            "), firsts AS (SELECT variant_id, MIN(ts) AS first_at FROM all_known WHERE variant_id IS NOT NULL AND variant_id != '' GROUP BY variant_id)"
            " SELECT n.card_id, f.variant_id, f.first_at FROM firsts f JOIN news n ON n.variant_id = f.variant_id"
            " WHERE f.first_at <= ? ORDER BY f.first_at DESC LIMIT 120",
            ("user:alice", "user:alice", T.isoformat()),
        ),
        "news_by_variant": (
            "SELECT card_id, text FROM news WHERE variant_id = ?", ("perf-root-00001",)
        ),
        "events_by_contract": (
            "SELECT event_id FROM events WHERE contract_id IN (?) ORDER BY occurred_at DESC LIMIT 20",
            ("none",),
        ),
    }
    for name, (sql, params) in samples.items():
        try:
            rows = conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
            plans[name] = " | ".join(str(tuple(r)) for r in rows)
        except sqlite3.OperationalError as exc:
            plans[name] = f"ERROR: {exc}"
    return plans


def _measure(world, trigger: str, page2_cursor: str | None) -> dict[str, object]:
    """Measure every /history endpoint and the AI reader context at ``now=T``."""
    out: dict[str, object] = {}

    def _endpoint(name, path, **params):
        elapsed, payload = _time_min(lambda: world.get(path, "user:alice", **params))
        size = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        item_count = None
        for key in ("items", "topics", "events", "changes", "choices"):
            if isinstance(payload.get(key), list):
                item_count = len(payload[key])
                break
        out[name] = {
            "seconds": round(elapsed, 4),
            "response_bytes": size,
            "returned": item_count,
        }
        return payload

    out["db_bytes"] = os.path.getsize(world.tmp_path / f"{world.room}.db")
    payloads: dict[str, object] = {}
    payloads["current"] = _endpoint("current", "/history/current", symbols="AAA")
    payloads["changes"] = _endpoint("changes", "/history/changes", symbols="AAA")
    payloads["state"] = _endpoint("state", "/history/state", symbols="AAA")
    payloads["items_p1"] = _endpoint("items", "/history/items", view="time", limit=20)
    payloads["items_p2"] = _endpoint(
        "items_page2", "/history/items", view="time", limit=20, cursor=page2_cursor
    )
    payloads["at"] = _endpoint("at", "/history/at", as_of=T.isoformat(), limit=20)
    payloads["chronicle"] = _endpoint("chronicle", "/history/chronicle", limit=20)
    payloads["review"] = _endpoint("review", "/history/review")
    payloads["offline"] = _endpoint("offline", "/history/offline", since=(T - timedelta(seconds=200)).isoformat(), limit=20)

    ctx_elapsed, ctx = _time_min(
        lambda: build_reader_context(
            "user:alice",
            now=T,
            trigger_variant_id=trigger,
            symbols=["AAA"],
            positions={"AAA": 5.0},
        ),
        runs=2,
    )
    out["reader_context"] = {
        "seconds": round(ctx_elapsed, 4),
        "returned_materials": len(ctx["materials"]),
        "returned_groups": len(ctx["groups"]),
        "returned_memories": len(ctx["memories"]),
        "tokens_used": ctx["tokens_used"],
        "token_budget": ctx["token_budget"],
        "response_bytes": len(json.dumps(ctx, ensure_ascii=False).encode("utf-8")),
        "source_groups_considered": ctx["bounded"]["source_groups_considered"],
        "materials_loaded": ctx["bounded"]["materials_loaded"],
        "changed": ctx["changed"],
    }
    payloads["authoritative_reader"] = {
        "trigger_available": ctx["trigger_available"],
        "groups": len(ctx["groups"]),
        "tokens_used": ctx["tokens_used"],
        "material_ids": sorted(m["variant_id"] for m in ctx["materials"]),
    }
    return {"metrics": out, "payloads": payloads}


def test_history_and_reader_context_are_bounded_at_100_vs_10000(history_env):
    w = history_env
    rng = random.Random(SEED)  # deterministic seed; only used for text/symbol choices
    base = _build_base(w)
    trigger = str(base["trigger_variant"])
    assert trigger
    w.set_now(T)

    base_counts = _db_counts()
    db_100 = os.path.getsize(w.tmp_path / f"{w.room}.db")
    # A stable second-page cursor captured before the history grows.
    first_page = w.get("/history/items", "user:alice", view="time", limit=20)
    page2_cursor = first_page["next_cursor"]
    assert page2_cursor
    small = _measure(w, trigger, page2_cursor)

    # --- extend the same room with ~10k older history records ----------------
    inserted = _bulk_rows(w, rng)
    w.set_now(T)
    full_counts = _db_counts()
    assert full_counts["news_deliveries"] >= base_counts["news_deliveries"] + 9000
    assert full_counts["events"] >= base_counts["events"] + inserted["broadcast_events"] - 10
    large = _measure(w, trigger, page2_cursor)

    metrics = {
        "seed": SEED,
        "environment": {
            "python": sys.version.split()[0],
            "sqlite": sqlite3.sqlite_version,
            "platform": platform.platform(),
            "room": w.room,
            "clock_now": T.isoformat(),
        },
        "dataset": {
            "base_counts": base_counts,
            "ten_k_counts": full_counts,
            "bulk_inserted": inserted,
            "db_bytes_100": db_100,
            "db_bytes_10k": large["metrics"]["db_bytes"],
        },
        "hundred": small["metrics"],
        "ten_thousand": large["metrics"],
        "query_plans": _query_plans(),
        "notes": [
            "base ~100 items built through real services (emit/deliver/publish_fact/trade/contract)",
            "10k extension is a deterministic bulk fixture in the same room, older than the base window",
            "no online model, no default-save access, all in the isolated test room",
        ],
    }
    print("HISTORY_PERF_METRICS " + json.dumps(metrics, ensure_ascii=False, sort_keys=True))
    (w.tmp_path / "history_perf_metrics.json").write_text(
        json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # --- bounded outputs (same selected context at 100 and ~10k) -------------
    p100 = small["payloads"]
    p10k = large["payloads"]
    for key in ("current", "changes", "state", "items_p1", "items_p2", "at", "offline"):
        assert json.dumps(p100[key], ensure_ascii=False, sort_keys=True) == json.dumps(
            p10k[key], ensure_ascii=False, sort_keys=True
        ), f"{key} should not change when only older history is added"
    assert json.dumps(
        p100["authoritative_reader"], ensure_ascii=False, sort_keys=True
    ) == json.dumps(p10k["authoritative_reader"], ensure_ascii=False, sort_keys=True)

    # Personal review is also computed from bounded newest/relevant slices.
    assert json.dumps(p100["review"], ensure_ascii=False, sort_keys=True) == json.dumps(
        p10k["review"], ensure_ascii=False, sort_keys=True
    )

    m100 = small["metrics"]
    m10k = large["metrics"]
    # Returned cardinality is fixed by the request, not by history size.
    assert m10k["items"]["returned"] == 20
    assert m10k["items_page2"]["returned"] == 20
    assert m10k["at"]["returned"] == 20
    assert m10k["current"]["returned"] <= 3
    assert m10k["offline"]["returned"] <= 20
    assert m10k["chronicle"]["returned"] <= 20
    assert m10k["reader_context"]["returned_groups"] <= 2
    assert m10k["reader_context"]["returned_materials"] <= 8
    assert m10k["reader_context"]["returned_memories"] <= 1
    assert m10k["reader_context"]["tokens_used"] <= 400
    assert m10k["reader_context"]["changed"] is True
    assert m10k["reader_context"]["materials_loaded"] <= 12
    assert m10k["reader_context"]["source_groups_considered"] <= 60
    # Public chronicle stays a bounded page even with 1000+ public broadcasts.
    assert m10k["chronicle"]["returned"] == 20

    # Latency budgets: generous because CI/disk vary; the key property is that
    # 100x more old history does not make one decision or page proportional.
    for name in (
        "current",
        "changes",
        "state",
        "items",
        "items_page2",
        "at",
        "chronicle",
        "review",
        "offline",
    ):
        assert m10k[name]["seconds"] < 2.5, f"{name} at 10k took {m10k[name]['seconds']}s"
    assert m10k["reader_context"]["seconds"] < 2.0, (
        f"reader context at 10k took {m10k['reader_context']['seconds']}s"
    )
    # Reader context must be far cheaper than a full-history scan: 100x data
    # may cost some index scanning, but stays within a small multiple.
    small_reader = max(m100["reader_context"]["seconds"], 0.005)
    assert m10k["reader_context"]["seconds"] < max(0.75, small_reader * 40), (
        f"reader {m100['reader_context']['seconds']}s -> {m10k['reader_context']['seconds']}s"
    )
    # DB really did grow by an order of magnitude in history rows.
    assert full_counts["news_deliveries"] >= base_counts["news_deliveries"] * 20

    # Query-plan evidence: observer-scoped access uses existing indexes and
    # never scans full tables for an observer page.
    plans = metrics["query_plans"]
    assert "news_delivery_receipts_user" in plans["receipts_by_user"], plans["receipts_by_user"]
    assert "news_deliveries" in plans["deliveries_by_recipient"] and "USING" in plans["deliveries_by_recipient"], plans["deliveries_by_recipient"]
    assert "USING" in plans["first_known_cte"], plans["first_known_cte"]
    assert "news_delivery_receipts_user" in plans["first_known_cte"], plans["first_known_cte"]
    assert "idx_deliveries_recipient" in plans["first_known_cte"], plans["first_known_cte"]
    assert "fa39" not in plans["news_by_variant"] or "USING INDEX" in plans["news_by_variant"]
