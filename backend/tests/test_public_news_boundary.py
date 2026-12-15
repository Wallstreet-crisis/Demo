import asyncio
import json
from unittest.mock import AsyncMock
import sqlite3

from ifrontier.infra.sqlite import event_store, news
from ifrontier.services.news import NewsService
from ifrontier.app.ws import WsHub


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
    news.init_news_relationships_schema()
    service = NewsService(event_store.SqliteEventStore())
    service.broadcast_variant(variant_id="private", channel="GLOBAL_MANDATORY",
                              visibility_level="NORMAL", actor_id="system")
    assert {r.text for r in news.list_news()} == {"public", "private"}
    conn.execute("UPDATE news SET is_suppressed=1")
    assert not news.list_news()
    conn.close()


def test_room_sockets_only_receive_public_news():
    async def exercise():
        hub = WsHub()
        socket = AsyncMock()
        hub._channels["room:default:events"] = {socket}
        await hub.broadcast_json("events", {"event_type": "news.variant_emitted"})
        await hub.broadcast_many(["events"], {"event_type": "EventType.NEWS_DELIVERED"})
        socket.send_text.assert_not_awaited()
        await hub.broadcast_many(["events"], {"event_type": "EventType.NEWS_BROADCASTED"})
        socket.send_text.assert_awaited_once()

    asyncio.run(exercise())
