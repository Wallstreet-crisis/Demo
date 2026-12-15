import json
import sqlite3

from ifrontier.infra.sqlite import event_store, news


def test_public_feed_requires_broadcast_of_exact_variant(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    monkeypatch.setattr(news, "get_connection", lambda: conn)
    monkeypatch.setattr(event_store, "get_connection", lambda: conn)
    event_store.init_event_store_schema()
    news.init_news_schema()
    news.save_news("card", "LEAK", text="internal")
    for variant in ("public", "private"):
        news.save_news("card", "LEAK", variant_id=variant, text=variant)
    assert not news.list_news()
    for i, kind in enumerate(("broadcasted", "broadcasted", "delivered")):
        payload = {"variant_id": "private" if i == 2 else "public"}
        conn.execute(
            "INSERT INTO events(event_id,event_type,occurred_at,payload_json) VALUES(?,?,?,?)",
            (str(i), "news." + kind, str(i), json.dumps(payload)),
        )
    assert [(r.text, r.published_at) for r in news.list_news()] == [("public", "1")]
    conn.execute("UPDATE news SET is_suppressed=1")
    assert not news.list_news()
    conn.close()
