# Stability / bounded-query benchmark

- seeded unread receipts: 20000; DB size: 1474560 → 20688896 bytes
- candidate query (limit 200): {'n': 25, 'p50_ms': 48.87, 'p95_ms': 51.065, 'max_ms': 53.629, 'mean_ms': 48.46}
- query plan: ['SEARCH r USING INDEX idx_news_receipt_user_unread_order (user_id=? AND first_read_at=?)', 'SEARCH d USING INDEX sqlite_autoindex_news_deliveries_1 (delivery_id=?)', 'SEARCH n USING INDEX idx_news_variant_id (variant_id=?)']
- group selection: {'n': 25, 'p50_ms': 2.476, 'p95_ms': 3.213, 'max_ms': 3.621, 'mean_ms': 2.537}; groups=200
- receipt lookup: {'n': 100, 'p50_ms': 0.252, 'p95_ms': 0.342, 'max_ms': 1.2, 'mean_ms': 0.275}
- reader context: 807.423 ms; tokens=41/400; materials=0
- tick dispatch (200 due tasks): {'n': 8, 'p50_ms': 2698.922, 'p95_ms': 4189.297, 'max_ms': 4189.297, 'mean_ms': 2944.584}
