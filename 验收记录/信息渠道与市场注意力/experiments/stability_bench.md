# Stability / bounded-query benchmark

- seeded unread receipts: 10000; DB size: 1474560 → 10977280 bytes
- candidate query (limit 200): {'n': 25, 'p50_ms': 49.627, 'p95_ms': 55.858, 'max_ms': 110.807, 'mean_ms': 49.528}
- query plan: ['SEARCH r USING INDEX idx_news_receipt_user_unread_order (user_id=? AND first_read_at=?)', 'SEARCH d USING INDEX sqlite_autoindex_news_deliveries_1 (delivery_id=?)', 'SEARCH n USING INDEX idx_news_variant_id (variant_id=?)']
- group selection: {'n': 25, 'p50_ms': 2.522, 'p95_ms': 3.028, 'max_ms': 3.183, 'mean_ms': 2.573}; groups=200
- receipt lookup: {'n': 100, 'p50_ms': 0.2, 'p95_ms': 0.436, 'max_ms': 0.881, 'mean_ms': 0.225}
- reader context: 402.578 ms; tokens=107/400; materials=2
- tick dispatch (200 due tasks): {'n': 8, 'p50_ms': 2655.308, 'p95_ms': 6063.72, 'max_ms': 6063.72, 'mean_ms': 3268.277}
