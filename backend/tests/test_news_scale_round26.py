"""Design 28 / M6: 3k-unread-receipt query/index scale guard."""
from __future__ import annotations

import random
import time

from news_time_legacy import assert_timing_mode
from news_time_support import t, timed_news_room

from ifrontier.infra.sqlite import news_flow as flow_db
from ifrontier.services import news_attention, news_reader_context

BOT = "bot:ret:1"
N = 3000


def _seed(conn, n: int) -> None:
    now = t(0).isoformat()
    news_rows = [
        (f"scale-c-{i}", f"scale-v-{i}", "MAJOR_EVENT", f"scale material {i}", '["BLUEGOLD"]', now, now, "user:bench")
        for i in range(n)
    ]
    delivery_rows = [
        (f"scale-del-{i}", f"scale-c-{i}", f"scale-v-{i}", BOT, "user:bench", "NORMAL", "PRIVATE_SHARE", now, 0)
        for i in range(n)
    ]
    receipt_rows = [
        (
            BOT, f"scale-v-{i}", f"scale-v-{i}", f"scale-c-{i}", f"scale-del-{i}", now, "PRIVATE",
            "user:bench", 1, now, f"scale-del-{i}", None, None, None, "STRANGER_PRIVATE", now, None, None, now, now,
        )
        for i in range(n)
    ]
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


def test_attention_candidate_query_uses_unread_order_index_and_stays_bounded(timed_news_room, monkeypatch):
    assert_timing_mode("timed")
    monkeypatch.setenv("IF_NEWS_ATTENTION_CYCLE_MIN", "10")
    monkeypatch.setenv("IF_NEWS_ATTENTION_CYCLE_MAX", "10")
    monkeypatch.setenv("IF_NEWS_NATURAL_FORWARD_PROBABILITY", "0")
    random.seed(20261219)
    h = timed_news_room("scale-guard", players={"alice": 100_000.0, "host": 100_000.0}, clock=t(0))
    with h.env.room_scope(h.room):
        flow_db.ensure_schema()
        conn = flow_db.get_connection()
        _seed(conn, N)
        conn.commit()
        plan = [
            str(row[-1])
            for row in conn.execute(
                "EXPLAIN QUERY PLAN SELECT r.user_id, r.variant_id FROM news_receipt_ledger r "
                "WHERE r.user_id = ? AND r.first_read_at IS NULL AND r.first_judged_at IS NULL "
                "ORDER BY r.first_delivered_at ASC, r.variant_id ASC LIMIT ?",
                (BOT, 200),
            ).fetchall()
        ]
        started = time.perf_counter()
        candidates = news_attention._load_candidates(BOT, limit=200)
        elapsed = time.perf_counter() - started
    assert len(candidates) == 200
    assert elapsed < 1.0, f"candidate query too slow at {N} unread receipts: {elapsed:.3f}s"
    assert any("idx_news_receipt_user_unread_order" in line for line in plan), plan
    assert not any("TEMP B-TREE" in line for line in plan), plan
    # Bounded reader context still honours the 400-token budget at this scale.
    ctx = news_reader_context.build_reader_context(BOT, now=t(0))
    assert ctx["tokens_used"] <= ctx["token_budget"] == 400
