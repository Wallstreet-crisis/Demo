# Stability / bounded-query benchmark

- seeded unread receipts: 100000; DB size: 1474560 → 99041280 bytes
- candidate query (limit 200): {'n': 25, 'p50_ms': 45.638, 'p95_ms': 55.799, 'max_ms': 60.731, 'mean_ms': 47.038}
- query plan: ['SEARCH r USING INDEX idx_news_receipt_user_unread_order (user_id=? AND first_read_at=?)', 'SEARCH d USING INDEX sqlite_autoindex_news_deliveries_1 (delivery_id=?)', 'SEARCH n USING INDEX idx_news_variant_id (variant_id=?)']
- group selection: {'n': 25, 'p50_ms': 2.549, 'p95_ms': 2.785, 'max_ms': 2.954, 'mean_ms': 2.459}; groups=200
- receipt lookup: {'n': 100, 'p50_ms': 0.25, 'p95_ms': 0.315, 'max_ms': 0.847, 'mean_ms': 0.235}
- reader context: 2046.798 ms; tokens=41/400; materials=0
- tick dispatch (200 due tasks): {'n': 8, 'p50_ms': 3067.256, 'p95_ms': 5651.115, 'max_ms': 5651.115, 'mean_ms': 3385.22}
