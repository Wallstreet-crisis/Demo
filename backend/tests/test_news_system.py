from __future__ import annotations

import sys
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.app.main import app
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite.ledger import create_account

client = TestClient(app)


def test_news_card_variant_mutate_propagate_and_inbox(monkeypatch) -> None:
    # Historical flow: pin the old mutation schedule explicitly so this test
    # keeps its p=1,r=2 one-unit=1.0 expectation; new-default behavior is
    # covered by test_news_pricing_safety.py.
    monkeypatch.setenv("IF_NEWS_MUTATION_FIRST_CHAR_CASH", "1.0")
    monkeypatch.setenv("IF_NEWS_MUTATION_GROWTH_RATIO", "2.0")
    # Use unique ids to avoid cross-test pollution in the shared SQLite database
    u_author = f"user:author:{uuid4()}"
    u_follower = f"user:follower:{uuid4()}"

    # Cash-backed costs are explicit: mutation/propagation may consume cash.
    # Keep the buyer comfortably above the survival line after the server
    # quote (2000 for the default RUMOR blueprint), so the later mutation is
    # not blocked by the bankruptcy guard.
    create_account(u_author, owner_type="user", initial_cash=100_000.0)

    # follower follows author, so author can propagate to follower
    resp = client.post(
        "/social/follow",
        json={"follower_id": u_follower, "followee_id": u_author},
    )
    assert resp.status_code == 200

    # 玩家不直接创建卡牌：通过 store/purchase 购买获得 card + root variant，并投递给自己。
    # P2/E: the purchase is server-quoted; `price_cash` is only a maximum
    # budget and the root text comes from the server quote (not initial_text).
    # Use a generous budget so the blueprint quote (randomised around 2000)
    # is always affordable.
    resp = client.post(
        "/news/store/purchase",
        json={
            "buyer_user_id": u_author,
            "kind": "RUMOR",
            "price_cash": 100_000.0,
            "truth_payload": {"chain_id": f"chain:{uuid4()}"},
            "symbols": ["BLUEGOLD"],
            "tags": ["test"],
        },
    )
    assert resp.status_code == 200
    payload = resp.json()
    card_id = payload["card_id"]
    root_variant_id = payload["variant_id"]
    assert card_id
    assert root_variant_id

    # mutate (fork).  Under the P2 cumulative pricing default (p=1, r=2) a
    # rewrite is charged by visible edit units; append one visible character
    # to the server-quoted root text so the edit is exactly 1 unit (cost 1.0)
    # and the flow stays the focus.
    root_text = str(news_db.get_variant(root_variant_id)["text"])
    new_text = root_text + "!"
    resp = client.post(
        "/news/variants/mutate",
        json={
            "parent_variant_id": root_variant_id,
            "editor_id": u_author,
            "new_text": new_text,
            "influence_cost": 1.0,
        },
    )
    assert resp.status_code == 200
    new_variant_id = resp.json()["new_variant_id"]
    assert resp.json()["edit_units"] == 1
    assert abs(float(resp.json()["cost_cash"]) - 1.0) < 1e-6

    # propagate mutated variant to followers
    resp = client.post(
        "/news/propagate",
        json={
            "variant_id": new_variant_id,
            "from_actor_id": u_author,
            "visibility_level": "NORMAL",
            "limit": 10,
        },
    )
    assert resp.status_code == 200
    assert resp.json()["delivered"] == 1

    # follower inbox should contain the message
    resp = client.get(f"/news/inbox/{u_follower}?limit=10")
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert len(items) >= 1
    assert any(x["variant_id"] == new_variant_id and x["text"] == new_text for x in items)


def test_news_broadcast_delivers_to_all_known_users(monkeypatch) -> None:
    u1 = f"user:broadcast:u1:{uuid4()}"
    u2 = f"user:broadcast:u2:{uuid4()}"

    # Create two users via follow so they are present in the news user table
    resp = client.post(
        "/social/follow",
        json={"follower_id": u2, "followee_id": u1},
    )
    assert resp.status_code == 200

    # 该测试只关心 broadcast 行为：用 GM/system 直接创建卡牌更稳定
    resp = client.post(
        "/news/cards",
        json={
            "actor_id": "system",
            "kind": "MAJOR_EVENT",
            "truth_payload": {"note": "global"},
        },
    )
    assert resp.status_code == 200
    card_id = resp.json()["card_id"]

    resp = client.post(
        "/news/variants/emit",
        json={
            "card_id": card_id,
            "author_id": "system",
            "text": "EARNINGS REPORT RELEASED.",
        },
    )
    assert resp.status_code == 200
    variant_id = resp.json()["variant_id"]

    monkeypatch.setenv("IF_ADMIN_TOKEN", "operator-test")
    resp = client.post(
        "/news/broadcast",
        headers={"X-Admin-Token": "operator-test"},
        json={
            "variant_id": variant_id,
            # The variant was authored by the trusted system; a regular player
            # may not turn someone else's version into a global broadcast.
            "actor_id": "system",
            "channel": "GLOBAL_MANDATORY",
            "visibility_level": "NORMAL",
            "limit_users": 5000,
        },
    )
    assert resp.status_code == 200
    assert resp.json()["delivered"] >= 2

    resp = client.get(f"/news/inbox/{u2}?limit=20")
    assert resp.status_code == 200
    assert any(x["variant_id"] == variant_id for x in resp.json()["items"])
