"""M2-A received/compare views: own receipts only, arrival order, visible lineage, no leaks."""

from __future__ import annotations

import pytest

from news_propagation_support import (  # noqa: F401 - fixture re-exported for pytest
    BASE_NOW,
    PropagationEnv,
    news_db,
    news_propagation,
    propagation_env,
)


def _at(env: PropagationEnv, seconds: float) -> str:
    return env.t(seconds).isoformat()


def _hidden_author_marker(payload: str) -> None:
    # No author/publisher/from-actor identifiers, truth payload, risk roll or patch text.
    assert "author_id" not in payload and "publisher_id" not in payload
    assert "from_actor_id" not in payload and "from_user" not in payload
    assert "truth_payload" not in payload and "risk_roll" not in payload
    assert "patch" not in payload.lower() and "diff_json" not in payload


def test_received_dedupe_and_compare_arrival_order_conflict(propagation_env: PropagationEnv):
    env = propagation_env
    env.set_now(0)
    card_id, root = env.seed_root(
        publisher="user:bob",
        text="original claim",
        truth_payload={"secret_truth": "HIDDEN-TRUTH-MARKER", "note": "hidden"},
    )
    _c, child = env.seed_child(root, editor="user:bob", new_text="rewritten claim!")
    # A sibling branch that alice never receives must never appear in her views.
    _c, unreceived_sibling = env.seed_child(root, editor="user:bob", new_text="hidden sibling")
    env.set_now(0)
    child_delivery = env.deliver(child, "user:alice", frm="system", reason="PAID_PROMOTION")
    env.deliver(root, "user:carol", frm="system", reason="PAID_PROMOTION")
    env.set_now(5)
    root_delivery = env.deliver(root, "user:alice", frm="system", reason="PAID_PROMOTION")
    env.set_now(8)
    env.deliver(root, "user:alice", frm="user:carol", reason="MANUAL_FORWARD")  # duplicate mention
    env.run_until(8)

    # -- received: own receipts, deduped per version, grouped by source, arrived order.
    resp = env.get("/news/flow/received", actor="user:alice")
    assert resp.status_code == 200, resp.text
    text = resp.text
    data = resp.json()
    assert data["ok"] is True and data["actor_id"] == "user:alice"
    assert data["count"] == 2 and data["group_count"] == 1
    assert data["deduplicated"] is True
    items = {it["variant_id"]: it for it in data["items"]}
    assert set(items) == {root, child}
    assert items[child]["text"] == "rewritten claim!"
    assert items[child]["mention_count"] == 1 and items[child]["first_delivered_at"] == _at(env, 0)
    assert items[root]["text"] == "original claim"
    assert items[root]["mention_count"] == 2
    assert items[root]["first_delivered_at"] == _at(env, 5)
    assert items[root]["last_delivered_at"] == _at(env, 8)
    group = data["groups"][0]
    assert group["card_id"] == card_id and group["source_group"] == card_id
    assert group["variant_ids"] == [child, root]  # first-arrival order within source
    assert [v["arrival_order"] for v in group["variants"]] == [1, 2]
    assert group["has_multiple_versions"] is True and group["has_conflict"] is True
    # Alice has not received the sibling; its id and text must be absent.
    assert unreceived_sibling not in text and "hidden sibling" not in text
    assert root_delivery and child_delivery
    _hidden_author_marker(text)
    assert "HIDDEN-TRUTH-MARKER" not in text and "bob" not in text.lower()

    # -- compare anchored on the child (which alice received first).
    cmp_resp = env.get("/news/flow/compare", actor="user:alice", params={"variant_id": child})
    assert cmp_resp.status_code == 200, cmp_resp.text
    ctext = cmp_resp.text
    cmp_data = cmp_resp.json()
    assert cmp_data["view"] == "RECEIVED_COMPARISON"
    assert cmp_data["anchor_variant_id"] == child and cmp_data["card_id"] == card_id
    assert cmp_data["source_group"] == card_id
    assert cmp_data["received_count"] == 2
    assert cmp_data["has_multiple_versions"] is True and cmp_data["has_conflict"] is True
    assert cmp_data["first_received_at"] == _at(env, 0)
    assert cmp_data["first_to_last_arrival_seconds"] == 5.0
    by_id = {v["variant_id"]: v for v in cmp_data["variants"]}
    assert [v["variant_id"] for v in cmp_data["variants"]] == [child, root]
    assert [v["arrival_order"] for v in cmp_data["variants"]] == [1, 2]
    assert set(by_id) == {root, child}
    # Visible lineage only among received versions.
    assert by_id[child]["visible_parent_variant_id"] == root
    assert by_id[child]["visible_ancestors"] == [root]
    assert by_id[child]["visible_lineage"] == [root, child]
    assert by_id[child]["visible_root_variant_id"] == root
    assert by_id[child]["relation_to_anchor"] == "same_version"
    assert by_id[child]["first_arrival_gap_seconds"] == 0.0
    assert by_id[child]["arrived_before_anchor"] is False and by_id[child]["arrived_after_anchor"] is False
    assert by_id[child]["text_differs_from_anchor"] is False
    assert by_id[root]["visible_parent_variant_id"] is None
    assert by_id[root]["visible_ancestors"] == []
    assert by_id[root]["visible_lineage"] == [root]
    assert by_id[root]["visible_root_variant_id"] == root
    assert by_id[root]["relation_to_anchor"] == "ancestor_of_anchor"
    assert by_id[root]["first_arrival_gap_seconds"] == 5.0
    assert by_id[root]["arrived_before_anchor"] is False and by_id[root]["arrived_after_anchor"] is True
    assert by_id[root]["text_differs_from_anchor"] is True
    # Unreceived sibling, hidden truth, hidden author and patch/diff never leak.
    assert unreceived_sibling not in ctext and "hidden sibling" not in ctext
    assert "HIDDEN-TRUTH-MARKER" not in ctext and "bob" not in ctext.lower()
    _hidden_author_marker(ctext)
    assert "patch" not in ctext.lower() and "diff_json" not in ctext

    # -- compare anchored on the parent: the received child is a visible descendant.
    cmp_root = env.get("/news/flow/compare", actor="user:alice", params={"variant_id": root})
    assert cmp_root.status_code == 200, cmp_root.text
    rby = {v["variant_id"]: v for v in cmp_root.json()["variants"]}
    assert rby[child]["relation_to_anchor"] == "descendant_of_anchor"
    assert rby[child]["first_arrival_gap_seconds"] == -5.0
    assert rby[child]["arrived_before_anchor"] is True
    assert rby[child]["text_differs_from_anchor"] is True
    assert rby[root]["relation_to_anchor"] == "same_version"
    assert unreceived_sibling not in cmp_root.text

    # -- compare by card_id only: no anchor, same received-only set, still ordered.
    by_card = env.get("/news/flow/compare", actor="user:alice", params={"card_id": card_id})
    assert by_card.status_code == 200, by_card.text
    card_data = by_card.json()
    assert card_data["anchor_variant_id"] is None
    assert [v["variant_id"] for v in card_data["variants"]] == [child, root]
    assert all("relation_to_anchor" not in v for v in card_data["variants"])
    assert unreceived_sibling not in by_card.text

    # -- compare on an unreceived version or unknown card: generic 404, never an oracle.
    unreceived = env.get("/news/flow/compare", actor="user:alice", params={"variant_id": unreceived_sibling})
    missing = env.get("/news/flow/compare", actor="user:alice", params={"variant_id": "variant-missing"})
    assert unreceived.status_code == 404 and missing.status_code == 404
    assert unreceived.text == missing.text
    assert "not found or not accessible" in unreceived.text
    other_card = env.get("/news/flow/compare", actor="user:alice", params={"card_id": "card-unknown"})
    assert other_card.status_code == 200
    assert other_card.json()["variants"] == [] and other_card.json()["received_count"] == 0
    neither = env.get("/news/flow/compare", actor="user:alice")
    assert neither.status_code == 400

    # -- another reader (carol) sees only her own root receipt; alice's child never leaks.
    carol = env.get("/news/flow/received", actor="user:carol")
    assert carol.status_code == 200
    cdata = carol.json()
    assert cdata["count"] == 1 and cdata["group_count"] == 1
    assert cdata["items"][0]["variant_id"] == root and cdata["items"][0]["mention_count"] == 1
    assert child not in carol.text and "rewritten claim!" not in carol.text
    carol_cmp = env.get("/news/flow/compare", actor="user:carol", params={"card_id": card_id})
    assert carol_cmp.status_code == 200
    assert [v["variant_id"] for v in carol_cmp.json()["variants"]] == [root]
    assert carol_cmp.json()["has_multiple_versions"] is False
    assert child not in carol_cmp.text
    carol_child = env.get("/news/flow/compare", actor="user:carol", params={"variant_id": child})
    assert carol_child.status_code == 404
    assert carol_child.text == missing.text

    # -- auth: identity comes from token only; spoofing/query override cannot see alice's view.
    anon = env.client.get("/news/flow/received", headers=env.base_headers)
    assert anon.status_code in (401, 403)
    spoof = env.client.get(
        "/news/flow/received",
        headers=env.auth("user:carol"),
        params={"actor_id": "user:alice"},
    )
    assert spoof.status_code in (400, 403)
    assert child not in spoof.text


def test_received_child_only_hides_hidden_root_until_it_arrives(propagation_env: PropagationEnv):
    env = propagation_env
    env.set_now(0)
    card_id, root = env.seed_root(
        publisher="user:bob",
        text="root secret",
        truth_payload={"secret_truth": "ROOT-TRUTH-MARKER"},
    )
    _c, child = env.seed_child(root, editor="user:bob", new_text="child visible")
    env.set_now(0)
    env.deliver(child, "user:alice", frm="system", reason="PAID_PROMOTION")
    env.run_until(0)

    received = env.get("/news/flow/received", actor="user:alice")
    assert received.status_code == 200
    data = received.json()
    assert data["count"] == 1
    item = data["items"][0]
    assert item["variant_id"] == child and item["text"] == "child visible"
    # The parent root was never received: no id, no ancestry, no root text, no author.
    assert item["visible_parent_variant_id"] is None
    assert item["visible_ancestors"] == []
    assert item["visible_root_variant_id"] is None
    assert root not in received.text and "root secret" not in received.text
    assert "ROOT-TRUTH-MARKER" not in received.text and "bob" not in received.text.lower()

    cmp_resp = env.get("/news/flow/compare", actor="user:alice", params={"variant_id": child})
    assert cmp_resp.status_code == 200
    cdata = cmp_resp.json()
    assert cdata["received_count"] == 1
    only = cdata["variants"][0]
    assert only["variant_id"] == child
    assert only["visible_parent_variant_id"] is None
    assert only["visible_ancestors"] == [] and only["visible_lineage"] == [child]
    assert only["visible_root_variant_id"] is None
    assert root not in cmp_resp.text and "root secret" not in cmp_resp.text
    assert "ROOT-TRUTH-MARKER" not in cmp_resp.text and "bob" not in cmp_resp.text.lower()
    # Asking for the unreceived root or hidden sibling is a generic 404.
    hidden_root = env.get("/news/flow/compare", actor="user:alice", params={"variant_id": root})
    missing = env.get("/news/flow/compare", actor="user:alice", params={"variant_id": "nope"})
    assert hidden_root.status_code == 404 and hidden_root.text == missing.text

    # Once the root actually arrives (later), visible lineage/root may appear, ordered
    # by first room-clock arrival: child (0) then root (6).
    env.set_now(6)
    env.deliver(root, "user:alice", frm="system", reason="PAID_PROMOTION")
    env.run_until(6)
    after = env.get("/news/flow/compare", actor="user:alice", params={"variant_id": child})
    assert after.status_code == 200, after.text
    adata = after.json()
    assert [v["variant_id"] for v in adata["variants"]] == [child, root]
    vby = {v["variant_id"]: v for v in adata["variants"]}
    assert vby[child]["visible_parent_variant_id"] == root
    assert vby[child]["visible_ancestors"] == [root]
    assert vby[child]["visible_root_variant_id"] == root
    assert vby[root]["visible_root_variant_id"] == root
    assert vby[child]["arrival_order"] == 1 and vby[root]["arrival_order"] == 2
    assert vby[root]["first_arrival_gap_seconds"] == 6.0
    assert "root secret" in after.text and "ROOT-TRUTH-MARKER" not in after.text
    assert "bob" not in after.text.lower()


def test_compare_visible_lineage_skips_unreceived_middle_but_keeps_received_root(propagation_env: PropagationEnv):
    env = propagation_env
    env.set_now(0)
    card_id, root = env.seed_root(publisher="user:bob", text="v0 root")
    _c, child1 = env.seed_child(root, editor="user:bob", new_text="v1 hidden middle")
    _c, child2 = env.seed_child(child1, editor="user:bob", new_text="v2 delivered leaf")
    env.set_now(0)
    env.deliver(root, "user:alice", frm="system", reason="PAID_PROMOTION")
    env.set_now(4)
    env.deliver(child2, "user:alice", frm="system", reason="PAID_PROMOTION")
    env.run_until(4)

    resp = env.get("/news/flow/compare", actor="user:alice", params={"card_id": card_id})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert [v["variant_id"] for v in data["variants"]] == [root, child2]
    by_id = {v["variant_id"]: v for v in data["variants"]}
    assert child1 not in resp.text and "v1 hidden middle" not in resp.text
    # Root was received, so it is visible; the unreceived middle is skipped, not exposed.
    assert by_id[child2]["visible_root_variant_id"] == root
    assert by_id[child2]["visible_ancestors"] == [root]
    assert by_id[child2]["visible_lineage"] == [root, child2]
    assert by_id[child2]["visible_parent_variant_id"] is None
    assert by_id[child2]["mutation_depth"] == 2 and by_id[child2]["is_rewritten"] is True
    # Anchored on the leaf: the received root still shows as a visible ancestor, with
    # the hidden middle never named or text-exposed.
    anchored = env.get("/news/flow/compare", actor="user:alice", params={"variant_id": child2})
    assert anchored.status_code == 200, anchored.text
    adata = anchored.json()
    aby = {v["variant_id"]: v for v in adata["variants"]}
    assert aby[root]["relation_to_anchor"] == "ancestor_of_anchor"
    assert aby[child2]["relation_to_anchor"] == "same_version"
    assert aby[child2]["visible_parent_variant_id"] is None
    assert child1 not in anchored.text and "v1 hidden middle" not in anchored.text
    # The hidden middle itself (unreceived by alice) is a generic 404.
    hidden = env.get("/news/flow/compare", actor="user:alice", params={"variant_id": child1})
    assert hidden.status_code == 404
    assert hidden.text == env.get("/news/flow/compare", actor="user:alice", params={"variant_id": "xx"}).text


def test_parent_child_race_child_overtakes_and_both_are_comparable(propagation_env: PropagationEnv, monkeypatch):
    """Child (manual) reaches a reader before the parent's natural hop, covers more
    readers, and both versions remain comparable in arrival order without leaks."""
    env = propagation_env
    monkeypatch.setenv("IF_NEWS_NATURAL_FORWARD_PROBABILITY", "1.0")
    monkeypatch.setenv("IF_NEWS_NATURAL_FORWARD_DELAY_MIN", "20")
    monkeypatch.setenv("IF_NEWS_NATURAL_FORWARD_DELAY_MAX", "20")
    monkeypatch.setenv("IF_NEWS_TRANSFER_DELAY_MIN", "4")
    monkeypatch.setenv("IF_NEWS_TRANSFER_DELAY_MAX", "4")
    monkeypatch.setenv("IF_NEWS_NATURAL_TARGETS_MIN", "1")
    monkeypatch.setenv("IF_NEWS_NATURAL_TARGETS_MAX", "1")
    monkeypatch.setenv("IF_NEWS_NATURAL_FALLBACK_TO_REACHABLE", "0")
    env.add_player("dave")
    env.add_player("erin")
    env.follow("user:carol", "bot:a")  # parent's natural hop target is carol

    env.set_now(0)
    card_id, root = env.seed_root(publisher="user:alice", text="race parent")
    env.deliver(root, "bot:a", frm="system", reason="PAID_PROMOTION")
    env.run_until(0)  # bot:a's natural opportunity is due at 20

    env.set_now(5)
    _c, child = env.seed_child(root, editor="user:alice", new_text="race child")
    env.set_now(6)
    # Child is forwarded manually to three readers at t=6 and arrives at t=10.
    manual = env.manual_forward(
        "user:alice", child, targets=["user:carol", "user:dave", "user:erin"], key="race-child"
    )
    assert manual.status_code == 200, manual.text
    env.run_until(10)
    env.run_until(24)  # parent's natural decision at 20, delivery at 24

    # Child reached 3 readers at 10; parent reached bot:a (0) and carol (24).
    assert {d["to_player_id"] for d in env.deliveries(variant_id=child)} == {
        "user:carol", "user:dave", "user:erin",
    }
    assert {d["to_player_id"] for d in env.deliveries(variant_id=root)} == {"bot:a", "user:carol"}
    assert env.deliveries(variant_id=child, to_player_id="user:carol")[0]["delivered_at"] == _at(env, 10)
    assert env.deliveries(variant_id=root, to_player_id="user:carol")[0]["delivered_at"] == _at(env, 24)
    assert env.deliveries(variant_id=root, to_player_id="user:carol")[0]["from_actor_id"] == "bot:a"
    assert env.deliveries(variant_id=root, to_player_id="user:carol")[0]["delivery_reason"] == "NATURAL_FORWARD"

    # Human readers never get server-driven natural opportunities; bot:a's one
    # opportunity is the parent's natural hop to carol.
    assert [o["to_user"] for o in env.opportunities()] == ["bot:a"]
    assert env.opportunities()[0]["status"] == "SENT"

    # carol's own view: child first (10), parent second (24), same source/conflict.
    cmp_resp = env.get("/news/flow/compare", actor="user:carol", params={"card_id": card_id})
    assert cmp_resp.status_code == 200, cmp_resp.text
    ctext = cmp_resp.text
    cdata = cmp_resp.json()
    assert [v["variant_id"] for v in cdata["variants"]] == [child, root]
    assert cdata["has_multiple_versions"] is True and cdata["has_conflict"] is True
    vby = {v["variant_id"]: v for v in cdata["variants"]}
    assert vby[child]["arrival_order"] == 1 and vby[root]["arrival_order"] == 2
    assert vby[child]["first_delivered_at"] == _at(env, 10)
    assert vby[root]["first_delivered_at"] == _at(env, 24)
    assert vby[root]["text"] == "race parent" and vby[child]["text"] == "race child"
    assert vby[child]["visible_parent_variant_id"] == root
    assert vby[child]["visible_root_variant_id"] == root
    assert vby[child]["visible_ancestors"] == [root]
    assert vby[root]["visible_root_variant_id"] == root
    _hidden_author_marker(ctext)
    assert "alice" not in ctext.lower() and "bob" not in ctext.lower()
    # Anchored on the later parent: the child shows as a visible descendant that
    # arrived 14s earlier and differs in text.
    anchored = env.get("/news/flow/compare", actor="user:carol", params={"variant_id": root})
    assert anchored.status_code == 200, anchored.text
    aby = {v["variant_id"]: v for v in anchored.json()["variants"]}
    assert aby[child]["relation_to_anchor"] == "descendant_of_anchor"
    assert aby[child]["first_arrival_gap_seconds"] == -14.0
    assert aby[child]["arrived_before_anchor"] is True
    assert aby[child]["text_differs_from_anchor"] is True
    assert aby[root]["relation_to_anchor"] == "same_version"

    # Observables: child covers 3 readers vs parent 2; child wins the only conflict
    # reader; generations show seed -> forward hops; stop distribution is honest.
    obs = news_propagation.source_observables(card_id=card_id, now=env.current_dt())
    assert obs["variant_count"] == 2 and obs["root_variant_ids"] == [root]
    assert obs["recipients"] == ["bot:a", "user:carol", "user:dave", "user:erin"]
    assert obs["recipient_count"] == 4 and obs["news_users_total"] == 7
    assert obs["coverage_ratio"] == round(4 / 7, 4)
    assert obs["deliveries_total"] == 5  # 2 parent receipts + 3 child receipts
    assert obs["conflict_readers"] == ["user:carol"]
    assert obs["has_conflict"] is True and obs["has_multiple_versions"] is True
    assert obs["first_variant_wins"] == {root: 1, child: 3}
    assert obs["conflict_first_variant_wins"] == {child: 1}
    assert obs["generation_totals"] == {"0": 1, "1": 4}
    assert obs["edges"] == {
        "natural": 1,
        "manual": 3,
        "blocked": 0,
        "delivered_by_generation": {"1": 4},
    }
    assert obs["natural_stop"] == {"statuses": {"SENT": 1}, "reasons": {}}
    rv = next(v for v in obs["variants"] if v["variant_id"] == root)
    cv = next(v for v in obs["variants"] if v["variant_id"] == child)
    assert rv["recipient_count"] == 2 and cv["recipient_count"] == 3
    assert cv["recipient_count"] > rv["recipient_count"]  # child overtakes coverage
    assert rv["generations"]["0"]["recipients"] == ["bot:a"]
    assert rv["generations"]["1"]["recipients"] == ["user:carol"]
    assert cv["generations"]["1"]["recipients"] == ["user:carol", "user:dave", "user:erin"]
    assert rv["natural_opportunities"]["total"] == 1 and cv["natural_opportunities"]["total"] == 0

