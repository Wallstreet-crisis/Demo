"""M2-A manual forward: HTTP auth/idempotency/delay, real receipt, no-copy, leak guards."""

from __future__ import annotations

from datetime import timedelta

import pytest

from news_propagation_support import (  # noqa: F401 - fixture re-exported for pytest
    BASE_NOW,
    PropagationEnv,
    news_db,
    news_propagation,
    propagation_env,
)


def _pin_transfer(monkeypatch, seconds: int = 4) -> None:
    monkeypatch.setenv("IF_NEWS_TRANSFER_DELAY_MIN", str(seconds))
    monkeypatch.setenv("IF_NEWS_TRANSFER_DELAY_MAX", str(seconds))


def test_manual_forward_http_positive_delay_real_receipt_and_idempotency(propagation_env: PropagationEnv, monkeypatch):
    env = propagation_env
    _pin_transfer(monkeypatch, 4)
    env.set_now(0)
    card_id, root = env.seed_root(publisher="user:alice", text="manual root")

    env.set_now(10)
    resp = env.manual_forward("user:alice", root, targets=["user:carol"], key="req-manual-1")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True and body["mode"] == "MANUAL"
    assert body["variant_id"] == root
    assert body["actor_id"] == "user:alice"
    assert body["count"] == 1
    assert body["suppression"] == "NOT_APPLICABLE"
    edge = body["targets"][0]
    assert edge["to_user"] == "user:carol"
    assert edge["status"] == "PENDING"
    assert 3 <= edge["transfer_delay_seconds"] <= 6
    assert edge["edge_id"].startswith("fwd:")
    # planned is strictly after sent by the sampled positive delay
    assert edge["planned_delivered_at"] > edge["sent_at"]
    rows = env.edges(limit=10)
    assert len(rows) == 1
    stored = rows[0]
    assert stored["channel"] == "MANUAL"
    assert stored["status"] == "PENDING"
    assert stored["transfer_delay_seconds"] == 4
    assert stored["sent_at"] == "2026-12-18T00:00:10+00:00"
    assert stored["planned_delivered_at"] == "2026-12-18T00:00:14+00:00"
    assert stored["visibility_level"] == "NORMAL"

    # Before the positive transfer delay elapses there is no receipt.
    env.set_now(13)
    env.process()
    assert env.deliveries(variant_id=root, to_player_id="user:carol") == []
    received = env.get("/news/flow/received", actor="user:carol")
    assert received.status_code == 200
    assert received.json()["count"] == 0

    env.run_until(14)
    carol_deliveries = env.deliveries(variant_id=root, to_player_id="user:carol")
    assert len(carol_deliveries) == 1
    assert carol_deliveries[0]["delivered_at"] == "2026-12-18T00:00:14+00:00"
    assert carol_deliveries[0]["delivery_reason"] == "MANUAL_FORWARD"
    assert carol_deliveries[0]["from_actor_id"] == "user:alice"
    delivered_edge = env.edges(variant_id=root)[0]
    assert delivered_edge["status"] == "DELIVERED"
    assert delivered_edge["delivery_id"] == carol_deliveries[0]["delivery_id"]
    assert delivered_edge["delivered_at"] == carol_deliveries[0]["delivered_at"]

    # Real receipt view: deduplicated own item, text visible, no hidden authors/truth.
    received = env.get("/news/flow/received", actor="user:carol")
    assert received.status_code == 200
    data = received.json()
    assert data["count"] == 1 and data["group_count"] == 1
    item = data["items"][0]
    assert item["variant_id"] == root and item["card_id"] == card_id
    assert item["text"] == "manual root"
    assert item["mention_count"] == 1
    assert "author_id" not in item and "from_actor_id" not in item
    assert "truth_payload" not in received.text and "risk_roll" not in received.text
    assert "manual root" in received.text and "propagation fixture" not in received.text

    # HTTP replay returns the stored result without creating new edges/tasks/rows.
    replay = env.manual_forward("user:alice", root, targets=["user:carol"], key="req-manual-1")
    assert replay.status_code == 200, replay.text
    assert env.count("SELECT COUNT(*) FROM news_forward_edges") == 1
    assert len(env.deliveries(variant_id=root, to_player_id="user:carol")) == 1
    assert env.count("SELECT COUNT(*) FROM news_time_tasks WHERE kind IN ('NEWS_PROPAGATION_DELIVER','NEWS_PROPAGATION_FORWARD')") == 1

    # Direct service replay reports the current (delivered) state and is idempotent.
    direct = news_propagation.forward_manual(
        actor="user:alice",
        variant_id=root,
        to_player_ids=["user:carol"],
        request_key="req-manual-1",
        now=env.current_dt() + timedelta(seconds=5),
    )
    assert direct["idempotent"] is True
    assert direct["count"] == 1
    assert direct["targets"][0]["status"] == "DELIVERED"
    assert env.count("SELECT COUNT(*) FROM news_forward_edges") == 1


def test_forward_child_without_root_does_not_leak_hidden_root(propagation_env: PropagationEnv, monkeypatch):
    env = propagation_env
    _pin_transfer(monkeypatch, 3)
    env.set_now(0)
    card_id, root = env.seed_root(publisher="user:bob", text="bob hidden root")
    env.seed_child(root, editor="user:bob", new_text="bob child")
    # Fetch the child via the public card lineage (service-side fixture only).
    variants = env.query("SELECT variant_id FROM news WHERE parent_variant_id = ?", (root,))
    child = str(variants[0]["variant_id"])
    root_row = news_db.get_variant(root)
    assert root_row is not None
    root_published = str(root_row.get("published_at") or root_row.get("created_at") or "")
    env.deliver(child, "user:alice", frm="system", reason="PAID_PROMOTION")
    # Alice only ever received the child, never the root.
    assert env.deliveries(variant_id=root, to_player_id="user:alice") == []
    env.run_until(0)

    env.set_now(5)
    resp = env.manual_forward("user:alice", child, targets=["user:carol"], key="child-no-root-http")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    text = resp.text
    assert body["variant_id"] == child
    assert body["card_id"] == card_id
    for hidden in ("root_variant_id", "root_published_at", "natural_window_end", "visible_root_variant_id"):
        assert hidden not in body, f"{hidden} leaked: {body}"
    assert root not in text
    assert root_published and root_published not in text
    assert "parent_edge_id" not in body["targets"][0]
    assert "via_delivery_id" not in body["targets"][0]
    assert "bob" not in text.lower()  # author identity never exposed
    # The source card id is the same for parent and child; no hidden branch ids.
    assert env.count("SELECT COUNT(*) FROM news WHERE card_id = ? AND variant_id IS NOT NULL", (card_id,)) == 2

    # Direct service path has the same non-leak guarantee.
    direct = news_propagation.forward_manual(
        actor="user:alice",
        variant_id=child,
        to_player_ids=["bot:a"],
        request_key="child-no-root-direct",
        now=env.current_dt(),
    )
    assert "root_variant_id" not in direct and "root_published_at" not in direct
    assert root not in str(direct) and root_published not in str(direct)

    # After alice actually receives the root, the visible root may be reported.
    env.set_now(8)
    env.deliver(root, "user:alice", frm="system", reason="PAID_PROMOTION")
    env.set_now(9)
    resp2 = env.manual_forward("user:alice", child, targets=["user:carol"], key="child-with-root-http")
    assert resp2.status_code == 200, resp2.text
    body2 = resp2.json()
    assert body2["root_variant_id"] == root
    assert body2["visible_root_variant_id"] == root
    assert body2["root_published_at"]
    assert body2["natural_window_end"]
    assert "bob" not in resp2.text.lower()


def test_forward_validation_auth_targets_and_followers(propagation_env: PropagationEnv, monkeypatch):
    env = propagation_env
    _pin_transfer(monkeypatch, 4)
    env.set_now(0)
    card_id, root = env.seed_root(publisher="user:alice", text="validation root")
    hidden_card, hidden_root = env.seed_root(publisher="user:bob", text="bob private root")
    env.deliver(root, "user:carol", frm="system", reason="PAID_PROMOTION")
    env.follow("bot:a", "user:alice")  # follower of alice
    env.follow("bot:b", "user:alice")
    env.follow("user:alice", "user:carol")  # alice's followee; must not be a follower target
    env.run_until(0)

    env.set_now(3)
    # No token -> auth required (401/403), never a successful forward.
    no_token = env.client.post("/news/forward", headers=env.base_headers, json={"variant_id": root})
    assert no_token.status_code in (401, 403)
    assert env.edges() == []

    # Body actor mismatch is rejected by authz middleware.
    mismatch = env.post(
        "/news/forward",
        actor="user:alice",
        body={"variant_id": root, "to_player_ids": ["user:carol"], "actor_id": "user:carol"},
        key="mismatch-1",
    )
    assert mismatch.status_code == 403, mismatch.text
    assert env.edges() == []

    # Unreadable / unknown variant -> generic 404 (no oracle).
    unreadable = env.manual_forward("user:alice", hidden_root, targets=["user:carol"], key="unreadable-1")
    assert unreadable.status_code == 404, unreadable.text
    assert "not found or not accessible" in unreadable.text
    unknown = env.manual_forward("user:alice", "variant-does-not-exist", targets=["user:carol"], key="unknown-1")
    assert unknown.status_code == 404
    assert unknown.text == unreadable.text

    # Missing idempotency key.
    missing_key = env.post("/news/forward", actor="user:alice", body={"variant_id": root, "to_player_ids": ["user:carol"]})
    assert missing_key.status_code == 400, missing_key.text

    # Self, unknown, empty and oversized target lists.
    self_resp = env.manual_forward("user:alice", root, targets=["user:alice"], key="self-1")
    assert self_resp.status_code == 400 and "yourself" in self_resp.text
    unknown_target = env.manual_forward("user:alice", root, targets=["user:nobody"], key="unknown-target-1")
    assert unknown_target.status_code == 400 and "unknown" in unknown_target.text
    empty = env.post("/news/forward", actor="user:alice", body={"variant_id": root}, key="empty-1")
    assert empty.status_code == 400 and "target" in empty.text.lower()
    env.monkeypatch.setenv("IF_NEWS_FORWARD_MAX_TARGETS", "2")
    too_many = env.manual_forward("user:alice", root, targets=["user:carol", "bot:a", "bot:b"], key="many-1")
    assert too_many.status_code == 400 and "too many" in too_many.text.lower()
    env.monkeypatch.delenv("IF_NEWS_FORWARD_MAX_TARGETS", raising=False)
    assert env.edges() == []

    # Header/body key disagreement is rejected without writing.
    conflict = env.post(
        "/news/forward",
        actor="user:alice",
        body={"variant_id": root, "to_player_ids": ["user:carol"], "request_id": "body-key"},
        key="header-key",
    )
    assert conflict.status_code == 400 and "conflict" in conflict.text.lower()
    assert env.edges() == []

    # Followers mode targets alice's followers only (not her followees, not herself).
    followers = env.manual_forward("user:alice", root, followers=True, key="followers-1")
    assert followers.status_code == 200, followers.text
    fbody = followers.json()
    assert fbody["count"] == 2
    assert {t["to_user"] for t in fbody["targets"]} == {"bot:a", "bot:b"}
    assert all(t["status"] == "PENDING" for t in fbody["targets"])
    assert {e["to_user"] for e in env.edges()} == {"bot:a", "bot:b"}
    # A same key with different targets is rejected (idempotency conflict) and writes nothing.
    diff = env.manual_forward("user:alice", root, targets=["user:carol"], key="followers-1")
    assert diff.status_code in (400, 409), diff.text
    assert {e["to_user"] for e in env.edges()} == {"bot:a", "bot:b"}

    # Explicit + followers combined: explicit first, followers appended, no duplicates.
    combined = env.manual_forward(
        "user:alice",
        root,
        targets=["user:carol", "bot:a"],
        followers=True,
        key="combined-1",
    )
    assert combined.status_code == 200, combined.text
    assert [t["to_user"] for t in combined.json()["targets"]] == ["user:carol", "bot:a", "bot:b"]


def test_manual_forward_preserves_unique_holdings_and_credentials(propagation_env: PropagationEnv, monkeypatch):
    env = propagation_env
    _pin_transfer(monkeypatch, 3)
    env.set_now(0)
    card_id, root = env.seed_root(publisher="user:alice", text="rights root")

    def snapshot() -> dict[str, int]:
        tables = (
            "news_ownership",
            "news_inventory_instances",
            "news_inventory_events",
            "rights",
            "right_events",
            "accounts",
            "news_deliveries",
        )
        out = {}
        for table in tables:
            try:
                out[table] = env.count(f"SELECT COUNT(*) FROM {table}")
            except Exception:
                out[table] = -1
        return out

    credential_id = env.issue_unique_credential("user:alice", subject="unique-asset:viral")
    before = snapshot()
    assert env.count("SELECT COUNT(*) FROM rights WHERE credential_id = ?", (credential_id,)) == 1
    env.run_until(0)
    env.set_now(2)
    resp = env.manual_forward("user:alice", root, targets=["bot:a"], key="rights-1")
    assert resp.status_code == 200, resp.text
    env.run_until(6)
    after = snapshot()
    # Forwarding creates a real delivery (one row) and nothing else; no unique
    # ownership/collection/credential is copied to the recipient.
    assert after["news_deliveries"] == before["news_deliveries"] + 1
    for table in ("news_ownership", "news_inventory_instances", "news_inventory_events", "rights", "right_events", "accounts"):
        assert after[table] == before[table], f"{table} changed after forwarding"
    holder = env.query("SELECT holder_id FROM rights WHERE credential_id = ?", (credential_id,))
    assert holder[0]["holder_id"] == "user:alice"
    assert env.count("SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ? AND to_player_id = ?", (root, "bot:a")) == 1
