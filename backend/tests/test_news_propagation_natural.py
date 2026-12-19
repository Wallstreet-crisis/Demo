"""M2-A natural propagation: relay, dedupe, extinguish, window, privacy, reaction hook."""

from __future__ import annotations

import pytest

from news_propagation_support import (  # noqa: F401 - fixture re-exported for pytest
    BASE_NOW,
    PropagationEnv,
    news_db,
    news_propagation,
    propagation_env,
)
from ifrontier.infra.sqlite import news_flow as flow_db
from ifrontier.services import news_flow_natural


def _pin_natural(
    monkeypatch,
    *,
    probability: str = "1.0",
    decision: int = 20,
    transfer: int = 4,
    targets: int = 1,
    fallback: bool = False,
    window: int | None = None,
) -> None:
    monkeypatch.setenv("IF_NEWS_NATURAL_FORWARD_PROBABILITY", probability)
    monkeypatch.setenv("IF_NEWS_NATURAL_FORWARD_DELAY_MIN", str(decision))
    monkeypatch.setenv("IF_NEWS_NATURAL_FORWARD_DELAY_MAX", str(decision))
    monkeypatch.setenv("IF_NEWS_TRANSFER_DELAY_MIN", str(transfer))
    monkeypatch.setenv("IF_NEWS_TRANSFER_DELAY_MAX", str(transfer))
    monkeypatch.setenv("IF_NEWS_NATURAL_TARGETS_MIN", str(targets))
    monkeypatch.setenv("IF_NEWS_NATURAL_TARGETS_MAX", str(targets))
    monkeypatch.setenv("IF_NEWS_NATURAL_FALLBACK_TO_REACHABLE", "1" if fallback else "0")
    if window is not None:
        monkeypatch.setenv("IF_NEWS_NATURAL_WINDOW_SECONDS", str(window))


def _at(env: PropagationEnv, seconds: float) -> str:
    return env.t(seconds).isoformat()


def _read_and_seed(env: PropagationEnv, user: str, variant: str, at: float) -> None:
    """Design 28: a stranger private delivery only becomes a natural seed after
    the recipient's bounded reading cycle actually reads it."""
    flow_db.mark_read(user, variant, _at(env, at))
    news_flow_natural.ensure_natural_after_read(user, [variant], now=env.t(at))


def test_natural_two_hop_relay_uses_real_receipts_and_stops(propagation_env: PropagationEnv, monkeypatch):
    env = propagation_env
    _pin_natural(monkeypatch, decision=20, transfer=4, targets=1, fallback=False)
    runner = env.install_reaction_runner()
    # bot:b follows bot:a; bot:c follows bot:b; mutual a<->b must not make a cycle.
    env.follow("bot:b", "bot:a")
    env.follow("bot:a", "bot:b")
    env.follow("bot:c", "bot:b")

    env.set_now(0)
    card_id, root = env.seed_root(publisher="user:alice", text="two hop relay root")
    initial_delivery = env.deliver(root, "bot:a", frm="system", reason="PAID_PROMOTION")
    env.run_until(30)

    edges1 = env.edges(variant_id=root, channel="NATURAL")
    assert len(edges1) == 1, edges1
    e1 = edges1[0]
    assert e1["from_user"] == "bot:a" and e1["to_user"] == "bot:b"
    # First hop from a recipient: via is bot:a's own first receipt, but there is no
    # prior forward edge to parent off (depth 1, parent_edge_id None).
    assert e1["depth"] == 1 and e1["parent_edge_id"] is None
    assert e1["via_delivery_id"] == initial_delivery
    assert e1["sent_at"] == _at(env, 20)
    assert e1["planned_delivered_at"] == _at(env, 24)
    assert e1["delivered_at"] == _at(env, 24)
    assert e1["status"] == "DELIVERED"
    assert e1["delivery_reason"] == "NATURAL_FORWARD" and e1["visibility_level"] == "NORMAL"
    assert e1["root_variant_id"] == root and e1["source_group"] == card_id
    assert e1["natural_window_end"] == _at(env, 180)
    assert e1["delivery_id"] and e1["delivery_id"] != initial_delivery

    # Real receipts: first receipt ledger + messages + mention counts.
    receipts = {r["user_id"]: r for r in env.receipts(variant_id=root)}
    assert set(receipts) == {"bot:a", "bot:b"}
    assert receipts["bot:a"]["first_delivery_id"] == initial_delivery
    assert receipts["bot:a"]["first_delivered_at"] == _at(env, 0)
    assert receipts["bot:a"]["mention_count"] == 1
    assert receipts["bot:b"]["first_delivery_id"] == e1["delivery_id"]
    assert receipts["bot:b"]["first_delivered_at"] == _at(env, 24)
    assert receipts["bot:b"]["mention_count"] == 1
    first_b = news_propagation.first_effective_receipt("bot:b", root)
    assert first_b is not None and first_b["first_delivery_id"] == e1["delivery_id"]
    assert first_b["first_delivered_at"] == _at(env, 24)
    assert news_propagation.receipt_state_for_delivery(e1["delivery_id"])["is_first"] is True
    assert news_propagation.receipt_state_for_delivery(initial_delivery)["is_first"] is True

    opps = {o["to_user"]: o for o in env.opportunities(variant_id=root)}
    assert set(opps) == {"bot:a", "bot:b"}
    assert opps["bot:a"]["status"] == "SENT"
    assert opps["bot:a"]["targets_json"] == '["bot:b"]'
    assert opps["bot:b"]["status"] == "PENDING"
    assert opps["bot:b"]["decision_due_at"] == _at(env, 44)
    assert opps["bot:b"]["first_delivery_id"] == e1["delivery_id"]
    assert opps["bot:b"]["natural_window_end"] == _at(env, 180)

    # First receipt integrated with existing time-core reaction scheduling (bot:b only;
    # bot:a's initial receipt came from the direct seed path, not our delivery handler).
    assert len(runner.delivery_calls) == 1
    call = runner.delivery_calls[0]
    assert call["payload"]["delivery_id"] == e1["delivery_id"]
    assert call["payload"]["variant_id"] == root
    assert call["payload"]["to_player_id"] == "bot:b"
    assert call["payload"]["delivery_reason"] == "NATURAL_FORWARD"

    # Second hop arrives strictly later and is causally linked to edge 1 / bot:b's receipt.
    env.run_until(50)
    edges2 = env.edges(variant_id=root, channel="NATURAL")
    assert len(edges2) == 2
    e2 = next(e for e in edges2 if e["edge_id"] != e1["edge_id"])
    assert e2["from_user"] == "bot:b" and e2["to_user"] == "bot:c"
    assert e2["depth"] == 2
    assert e2["parent_edge_id"] == e1["edge_id"]
    assert e2["via_delivery_id"] == e1["delivery_id"]
    assert e2["sent_at"] == _at(env, 44)
    assert e2["delivered_at"] == _at(env, 48)
    assert e2["delivered_at"] > e1["delivered_at"]
    assert e2["delivery_id"] and e2["delivery_id"] != e1["delivery_id"]
    assert len(env.deliveries(variant_id=root, to_player_id="bot:c")) == 1
    first_c = news_propagation.first_effective_receipt("bot:c", root)
    assert first_c["first_delivery_id"] == e2["delivery_id"]
    assert first_c["first_delivered_at"] == _at(env, 48)
    assert {o["to_user"]: o["status"] for o in env.opportunities(variant_id=root)}["bot:c"] == "PENDING"
    # bot:b -> bot:c also triggers the reaction hook once for bot:c.
    assert [c["payload"]["to_player_id"] for c in runner.delivery_calls] == ["bot:b", "bot:c"]

    # Third hop has no relations left; fallback is off -> honest natural stop, never a cycle.
    env.run_until(75)
    final_opps = {o["to_user"]: o for o in env.opportunities(variant_id=root)}
    assert set(final_opps) == {"bot:a", "bot:b", "bot:c"}
    assert final_opps["bot:c"]["status"] == "SKIPPED"
    assert final_opps["bot:c"]["reason"] == "NO_TARGETS"
    assert final_opps["bot:c"]["target_count"] == 0
    assert len(env.edges(variant_id=root)) == 2
    assert {e["to_user"] for e in env.edges(variant_id=root)} == {"bot:b", "bot:c"}
    # Relay stays a simple path: a->b->c, never an edge back to a prior recipient
    # (no cycle from the mutual follow relationship) and bot:c never sends.
    assert {(e["from_user"], e["to_user"]) for e in env.edges(variant_id=root)} == {
        ("bot:a", "bot:b"),
        ("bot:b", "bot:c"),
    }
    assert env.edges(variant_id=root, from_user="bot:c") == []
    assert env.tasks(status="PENDING") == []
    assert len(env.deliveries(variant_id=root)) == 3  # initial bot:a + edge1 bot:b + edge2 bot:c
    assert len(runner.delivery_calls) == 2  # duplicates/non-first never re-trigger


def test_natural_not_willing_extinguishes_without_edges(propagation_env: PropagationEnv, monkeypatch):
    env = propagation_env
    _pin_natural(monkeypatch, probability="0.0", decision=20, transfer=4, targets=1, fallback=False)
    env.follow("bot:b", "bot:a")
    env.set_now(0)
    card_id, root = env.seed_root(publisher="user:alice", text="unwilling root")
    env.deliver(root, "bot:a", frm="system", reason="PAID_PROMOTION")
    env.run_until(40)

    opps = env.opportunities(variant_id=root)
    assert len(opps) == 1
    opp = opps[0]
    assert opp["to_user"] == "bot:a"
    assert opp["status"] == "SKIPPED" and opp["reason"] == "NOT_WILLING"
    assert opp["willing"] == 0 and opp["roll"] is not None and 0.0 <= float(opp["roll"]) < 1.0
    assert opp["decision_due_at"] == _at(env, 20)
    assert opp["decision_at"] is None and opp["target_count"] == 0
    assert env.edges() == []
    assert env.tasks(kind="NEWS_PROPAGATION_FORWARD") == []
    assert [d["variant_id"] for d in env.deliveries(variant_id=root)] == [root]
    assert {r["user_id"]: r["mention_count"] for r in env.receipts(variant_id=root)} == {"bot:a": 1}

    # Further ticks never resurrect a skipped opportunity or deliver anything new.
    env.run_until(160)
    assert env.opportunities(variant_id=root)[0]["status"] == "SKIPPED"
    assert env.edges() == []
    assert len(env.deliveries(variant_id=root)) == 1
    assert news_propagation.first_effective_receipt("bot:a", root)["mention_count"] == 1


def test_natural_willing_but_no_targets_extinguishes(propagation_env: PropagationEnv, monkeypatch):
    env = propagation_env
    _pin_natural(monkeypatch, probability="1.0", decision=20, transfer=4, targets=1, fallback=False)
    env.set_now(0)
    card_id, root = env.seed_root(publisher="user:alice", text="no relation root")
    env.deliver(root, "bot:a", frm="system", reason="PAID_PROMOTION")
    env.run_until(35)

    opp = env.opportunities(variant_id=root, to_user="bot:a")[0]
    assert opp["willing"] == 1
    assert opp["status"] == "SKIPPED" and opp["reason"] == "NO_TARGETS"
    assert opp["decision_at"] == _at(env, 20)
    assert opp["target_count"] == 0
    assert env.edges() == []
    assert env.tasks(kind="NEWS_PROPAGATION_FORWARD") and all(t["status"] == "DONE" for t in env.tasks(kind="NEWS_PROPAGATION_FORWARD"))
    assert env.tasks(status="PENDING") == []
    # Fallback reachable pool is explicitly disabled; no late deliveries ever appear.
    env.run_until(170)
    assert env.edges() == []
    assert len(env.deliveries(variant_id=root)) == 1


def test_duplicate_arrivals_multi_path_one_receipt_one_opportunity_one_reaction(propagation_env: PropagationEnv, monkeypatch):
    """Natural hop + two manual hops converge on one recipient: 3 mentions, 1 first receipt."""
    env = propagation_env
    _pin_natural(monkeypatch, probability="1.0", decision=20, transfer=3, targets=1, fallback=False)
    runner = env.install_reaction_runner()
    env.follow("bot:b", "bot:a")
    env.set_now(0)
    card_id, root = env.seed_root(publisher="user:alice", text="multi path root")
    env.deliver(root, "user:carol", frm="system", reason="PAID_PROMOTION")
    env.deliver(root, "bot:a", frm="system", reason="PAID_PROMOTION")
    # t=20: bot:a decides naturally and commits a pending edge to bot:b (arrives at 24).
    env.run_until(20)
    natural_edges = env.edges(variant_id=root, channel="NATURAL")
    assert len(natural_edges) == 1
    natural_edge = natural_edges[0]
    assert natural_edge["status"] == "PENDING" and natural_edge["to_user"] == "bot:b"
    assert natural_edge["planned_delivered_at"] == _at(env, 23)
    assert env.deliveries(variant_id=root, to_player_id="bot:b") == []

    # Same room clock (t=20): two different senders manually forward to the same bot.
    env.set_now(20)
    r1 = env.manual_forward("user:alice", root, targets=["bot:b"], key="multi-m1")
    r2 = env.manual_forward("user:carol", root, targets=["bot:b"], key="multi-m2")
    assert r1.status_code == 200 and r2.status_code == 200, r1.text + r2.text
    m1_edge_id = r1.json()["targets"][0]["edge_id"]
    m2_edge_id = r2.json()["targets"][0]["edge_id"]
    assert m1_edge_id != m2_edge_id and m1_edge_id != natural_edge["edge_id"]
    # All three edges have the same positive 3s delay and arrive at t=23.  The natural
    # delivery task was enqueued first, so it is the first row/receipt; the two manual
    # arrivals are mentions only.
    env.run_until(24)

    all_edges = env.edges(variant_id=root)
    assert len(all_edges) == 3
    by_id = {e["edge_id"]: e for e in all_edges}
    m1, m2, nat = by_id[m1_edge_id], by_id[m2_edge_id], by_id[natural_edge["edge_id"]]
    assert m1["status"] == "DELIVERED" and m1["delivered_at"] == _at(env, 23)
    assert m2["status"] == "DELIVERED" and m2["delivered_at"] == _at(env, 23)
    assert nat["status"] == "DELIVERED" and nat["delivered_at"] == _at(env, 23)
    assert len(env.deliveries(variant_id=root, to_player_id="bot:b")) == 3
    first_row = env.deliveries(variant_id=root, to_player_id="bot:b")[0]
    first_delivery_id = first_row["delivery_id"]
    assert first_delivery_id == nat["delivery_id"]
    assert first_row["delivered_at"] == _at(env, 23)

    ledger = env.receipts(variant_id=root, user_id="bot:b")
    assert len(ledger) == 1
    assert ledger[0]["first_delivery_id"] == first_delivery_id
    assert ledger[0]["first_delivered_at"] == _at(env, 23)
    assert ledger[0]["mention_count"] == 3
    first = news_propagation.first_effective_receipt("bot:b", root)
    assert first["first_delivery_id"] == first_delivery_id
    assert first["mention_count"] == 3
    assert first["first_delivered_at"] == _at(env, 23)
    assert news_propagation.receipt_state_for_delivery(first_delivery_id)["is_first"] is True
    assert news_propagation.receipt_state_for_delivery(nat["delivery_id"])["is_first"] is True
    assert news_propagation.receipt_state_for_delivery(m1["delivery_id"])["is_first"] is False
    assert news_propagation.receipt_state_for_delivery(m2["delivery_id"])["is_first"] is False

    # One natural opportunity for bot:b (created at its first receipt), one reaction only.
    bot_b_opps = env.opportunities(variant_id=root, to_user="bot:b")
    assert len(bot_b_opps) == 1
    assert bot_b_opps[0]["first_delivery_id"] == first_delivery_id
    assert bot_b_opps[0]["first_delivered_at"] == _at(env, 23)
    assert bot_b_opps[0]["decision_due_at"] == _at(env, 43)
    bot_a_opps = env.opportunities(variant_id=root, to_user="bot:a")
    assert len(bot_a_opps) == 1 and bot_a_opps[0]["status"] == "SENT"

    # Reaction hook: exactly one call for bot:b's first effective receipt; duplicates skipped.
    calls_for_b = [c for c in runner.delivery_calls if c["payload"].get("to_player_id") == "bot:b"]
    assert len(calls_for_b) == 1
    assert calls_for_b[0]["payload"]["delivery_id"] == first_delivery_id
    assert calls_for_b[0]["payload"]["variant_id"] == root

    # Own-receipts projection deduplicates to one item with mention_count 3.
    # (Bots are server-driven and cannot claim player sessions; human HTTP views are
    # covered in test_news_propagation_views.py.  The projection is pure-read.)
    from ifrontier.services.news_flow_read import received_payload

    data = received_payload("bot:b")
    assert data["count"] == 1 and data["group_count"] == 1
    assert data["items"][0]["variant_id"] == root
    assert data["items"][0]["mention_count"] == 3
    assert data["groups"][0]["has_multiple_versions"] is False
    assert data["groups"][0]["has_conflict"] is False

    # bot:b's own natural opportunity decides at 43, finds no eligible relation,
    # stops honestly and never creates a 4th path.
    env.run_until(50)
    final_opp = env.opportunities(variant_id=root, to_user="bot:b")
    assert len(final_opp) == 1
    assert final_opp[0]["status"] == "SKIPPED" and final_opp[0]["reason"] == "NO_TARGETS"
    assert len(env.edges(variant_id=root)) == 3
    assert env.tasks(status="PENDING") == []
    assert len([c for c in runner.delivery_calls if c["payload"].get("variant_id") == root]) == 1


def test_natural_window_bound_to_root_never_extends(propagation_env: PropagationEnv, monkeypatch):
    env = propagation_env
    _pin_natural(monkeypatch, probability="1.0", decision=20, transfer=4, targets=1, fallback=False, window=180)
    runner = env.install_reaction_runner()
    env.follow("bot:b", "bot:a")
    env.set_now(0)
    card_id, root = env.seed_root(publisher="user:alice", text="window root")

    # Root delivered late but inside the window; decision lands at 170, delivery at 174.
    env.set_now(150)
    env.deliver(root, "bot:a", frm="system", reason="PAID_PROMOTION")
    env.run_until(155)
    opp_a = env.opportunities(variant_id=root, to_user="bot:a")[0]
    assert opp_a["status"] == "PENDING"
    assert opp_a["decision_due_at"] == _at(env, 170)
    assert opp_a["natural_window_end"] == _at(env, 180)
    assert opp_a["first_delivered_at"] == _at(env, 150)
    original_due = opp_a["decision_due_at"]

    # A duplicate re-delivery inside the window only adds a mention; it never re-rolls
    # the opportunity, resets its due time or extends the window.
    env.set_now(160)
    env.deliver(root, "bot:a", frm="user:alice", reason="MANUAL_FORWARD")
    env.process()
    env.process()
    opp_a2 = env.opportunities(variant_id=root, to_user="bot:a")
    assert len(opp_a2) == 1
    assert opp_a2[0]["decision_due_at"] == original_due
    assert opp_a2[0]["natural_window_end"] == _at(env, 180)
    assert opp_a2[0]["first_delivery_id"] == opp_a["first_delivery_id"]
    assert news_propagation.first_effective_receipt("bot:a", root)["mention_count"] == 2
    assert env.edges(variant_id=root) == []

    env.run_until(175)
    edge1 = env.edges(variant_id=root, channel="NATURAL")
    assert len(edge1) == 1
    edge1 = edge1[0]
    assert edge1["sent_at"] == _at(env, 170) and edge1["delivered_at"] == _at(env, 174)
    assert edge1["from_user"] == "bot:a" and edge1["to_user"] == "bot:b"
    assert len(env.deliveries(variant_id=root, to_player_id="bot:b")) == 1
    opp_a3 = env.opportunities(variant_id=root, to_user="bot:a")[0]
    assert opp_a3["status"] == "SENT" and opp_a3["decision_at"] == _at(env, 170)

    # bot:b's first receipt at 174 is inside the window, but its 20s decision lands at
    # 194 (>= 180): no task is queued and no new natural edge exists.
    opp_b = env.opportunities(variant_id=root, to_user="bot:b")[0]
    assert opp_b["status"] == "EXPIRED"
    assert opp_b["reason"] == "WINDOW_CLOSED_BEFORE_DECISION"
    assert opp_b["decision_due_at"] == _at(env, 194)
    assert opp_b["natural_window_end"] == _at(env, 180)
    assert env.edges(variant_id=root, channel="NATURAL") == [edge1]
    assert env.tasks(status="PENDING") == []
    assert len([c for c in runner.delivery_calls if c["payload"].get("variant_id") == root]) == 1

    # A child created/delivered at 170 still uses the ROOT's window (180), not its own
    # publish time + 180: first receipt at 170 + 20s decision >= 180 -> expired at birth.
    env.set_now(170)
    _card, child = env.seed_child(root, editor="user:alice", new_text="window child")
    env.deliver(child, "bot:a", frm="system", reason="PAID_PROMOTION")
    env.run_until(175)
    child_opps = env.opportunities(variant_id=child)
    assert len(child_opps) == 1
    child_opp = child_opps[0]
    assert child_opp["to_user"] == "bot:a"
    assert child_opp["root_variant_id"] == root
    assert child_opp["root_published_at"] == _at(env, 0)
    assert child_opp["natural_window_end"] == _at(env, 180)
    assert child_opp["status"] == "EXPIRED"
    assert child_opp["reason"] == "WINDOW_CLOSED_BEFORE_DECISION"
    assert env.edges(variant_id=child) == []
    assert env.tasks(status="PENDING") == []

    # Manual forward at 176 (inside window) delivers at 180 (after window): allowed as
    # manual, but the recipient's first receipt at 180 gets no natural opportunity.
    env.set_now(176)
    late = env.manual_forward("user:alice", root, targets=["bot:c"], key="late-manual")
    assert late.status_code == 200, late.text
    env.run_until(182)
    late_edge = next(e for e in env.edges(variant_id=root) if e["to_user"] == "bot:c" and e["channel"] == "MANUAL")
    assert late_edge["sent_at"] == _at(env, 176)
    assert late_edge["delivered_at"] == _at(env, 180)
    assert late_edge["status"] == "DELIVERED"
    assert len(env.deliveries(variant_id=root, to_player_id="bot:c")) == 1
    # Design 28: a stranger manual submission no longer seeds natural propagation
    # on receipt alone; only after the recipient actually reads it (simulated
    # here at the completed read time) may a (now-expired) opportunity exist.
    assert env.opportunities(variant_id=root, to_user="bot:c") == []
    _read_and_seed(env, "bot:c", root, 182)
    opp_c = env.opportunities(variant_id=root, to_user="bot:c")[0]
    assert opp_c["status"] == "EXPIRED"
    assert opp_c["reason"] == "OUTSIDE_NATURAL_WINDOW"
    assert opp_c["natural_window_end"] == _at(env, 180)
    # Only the manual edge to bot:c was added; no 2nd natural hop and no pending work.
    nat_edges = env.edges(variant_id=root, channel="NATURAL")
    assert len(nat_edges) == 1 and nat_edges[0]["to_user"] == "bot:b"
    assert [t for t in env.tasks(status="PENDING") if t["kind"] != "NEWS_ATTENTION_CYCLE"] == []


def test_natural_depth_limit_stops_relay(propagation_env: PropagationEnv, monkeypatch):
    env = propagation_env
    _pin_natural(monkeypatch, probability="1.0", decision=20, transfer=4, targets=1, fallback=False)
    monkeypatch.setenv("IF_NEWS_NATURAL_MAX_DEPTH", "1")
    env.follow("bot:b", "bot:a")
    env.follow("bot:c", "bot:b")
    env.set_now(0)
    card_id, root = env.seed_root(publisher="user:alice", text="depth root")
    env.deliver(root, "bot:a", frm="system", reason="PAID_PROMOTION")
    env.run_until(50)
    edges = env.edges(variant_id=root, channel="NATURAL")
    assert len(edges) == 1
    assert edges[0]["to_user"] == "bot:b" and edges[0]["depth"] == 1
    # bot:b received the hop at depth 1; forwarding again would be depth 2 > limit 1.
    opp_b = env.opportunities(variant_id=root, to_user="bot:b")[0]
    assert opp_b["status"] == "SKIPPED" and opp_b["reason"] == "DEPTH_LIMIT"
    assert opp_b["decision_at"] is None
    assert env.edges(variant_id=root, to_user="bot:c") == []
    assert env.tasks(status="PENDING") == []
    assert len(env.deliveries(variant_id=root)) == 2


def test_private_material_does_not_auto_spread_but_manual_keeps_private(propagation_env: PropagationEnv, monkeypatch):
    env = propagation_env
    _pin_natural(monkeypatch, probability="1.0", decision=20, transfer=4, targets=1, fallback=False)
    env.follow("bot:b", "bot:a")
    env.set_now(0)
    card_id, root = env.seed_root(publisher="user:alice", text="private brief root")
    private_delivery = env.deliver(root, "bot:a", frm="system", reason="PRIVATE_BRIEF", visibility="PRIVATE")
    env.run_until(30)

    opp_a = env.opportunities(variant_id=root, to_user="bot:a")[0]
    assert opp_a["status"] == "SKIPPED"
    assert opp_a["reason"].startswith("RESTRICTED_MATERIAL")
    assert len(env.edges(variant_id=root)) == 0
    assert env.tasks(kind="NEWS_PROPAGATION_FORWARD") == []
    assert [d["delivery_id"] for d in env.deliveries(variant_id=root)] == [private_delivery]

    # Manual targeted sharing still works for a readable version and preserves PRIVATE.
    env.set_now(35)
    manual = env.manual_forward("user:alice", root, targets=["bot:c"], key="private-manual")
    assert manual.status_code == 200, manual.text
    body = manual.json()
    assert body["targets"][0]["visibility_level"] == "PRIVATE"
    # The forwarded variant is the root itself; no hidden source author/text leaks.
    assert "bob" not in manual.text.lower()
    env.run_until(39)
    manual_edge = env.edges(variant_id=root, to_user="bot:c", channel="MANUAL")[0]
    assert manual_edge["status"] == "DELIVERED" and manual_edge["visibility_level"] == "PRIVATE"
    manual_delivery = env.deliveries(variant_id=root, to_player_id="bot:c")[0]
    assert manual_delivery["visibility_level"] == "PRIVATE" and manual_delivery["delivery_reason"] == "MANUAL_FORWARD"
    # The new recipient's first receipt is a stranger private submission and
    # does not seed natural propagation by itself; after the recipient reads it,
    # the material restriction still blocks natural follow-up.
    assert env.opportunities(variant_id=root, to_user="bot:c") == []
    _read_and_seed(env, "bot:c", root, 39)
    opp_c = env.opportunities(variant_id=root, to_user="bot:c")[0]
    assert opp_c["status"] == "SKIPPED" and opp_c["reason"].startswith("RESTRICTED_MATERIAL")
    assert len(env.edges(variant_id=root, channel="NATURAL")) == 0
    assert env.tasks(kind="NEWS_PROPAGATION_FORWARD") == []

    # Explicit opt-in unlock: private material may auto-spread, still marked PRIVATE.
    env.monkeypatch.setenv("IF_NEWS_NATURAL_ALLOW_PRIVATE", "1")
    env.monkeypatch.setenv("IF_NEWS_NATURAL_FORWARD_DELAY_MIN", "20")
    env.monkeypatch.setenv("IF_NEWS_NATURAL_FORWARD_DELAY_MAX", "20")
    env.set_now(60)
    _card2, unlock_root = env.seed_root(publisher="user:alice", text="private unlock root")
    env.deliver(unlock_root, "bot:a", frm="system", reason="PRIVATE_BRIEF", visibility="PRIVATE")
    env.run_until(90)
    unlock_edges = env.edges(variant_id=unlock_root, channel="NATURAL")
    assert len(unlock_edges) == 1
    unlock_edge = unlock_edges[0]
    assert unlock_edge["to_user"] == "bot:b" and unlock_edge["status"] == "DELIVERED"
    assert unlock_edge["visibility_level"] == "PRIVATE"
    unlock_delivery = env.deliveries(variant_id=unlock_root, to_player_id="bot:b")[0]
    assert unlock_delivery["visibility_level"] == "PRIVATE" and unlock_delivery["delivery_reason"] == "NATURAL_FORWARD"
    assert env.opportunities(variant_id=unlock_root, to_user="bot:b")[0]["status"] == "PENDING"
    # The root's first delivery was PRIVATE_BRIEF; nothing was rewritten or downgraded.
    assert env.deliveries(variant_id=unlock_root, to_player_id="bot:a")[0]["visibility_level"] == "PRIVATE"


def test_restricted_tag_material_does_not_auto_spread(propagation_env: PropagationEnv, monkeypatch):
    env = propagation_env
    _pin_natural(monkeypatch, probability="1.0", decision=20, transfer=4, targets=1, fallback=False)
    env.follow("bot:b", "bot:a")
    env.set_now(0)
    card_id, root = env.seed_root(
        publisher="user:alice", text="tagged restricted root", tags=["restricted_evidence"]
    )
    env.deliver(root, "bot:a", frm="system", reason="PAID_PROMOTION")
    env.run_until(30)
    opp = env.opportunities(variant_id=root, to_user="bot:a")[0]
    assert opp["status"] == "SKIPPED"
    assert opp["reason"] == "RESTRICTED_MATERIAL:RESTRICTED_MATERIAL"
    assert env.edges(variant_id=root) == []
    assert env.tasks(kind="NEWS_PROPAGATION_FORWARD") == []


def test_protected_market_original_does_not_auto_spread_and_holding_unchanged(propagation_env: PropagationEnv, monkeypatch):
    env = propagation_env
    _pin_natural(monkeypatch, probability="1.0", decision=20, transfer=4, targets=1, fallback=False)
    env.follow("bot:b", "bot:a")
    env.set_now(0)
    card_id, root = env.seed_root(publisher="user:alice", text="protected market root")
    instance_id = env.seed_protected_market_instance(root, owner="user:bob", disclose=False)
    env.deliver(root, "bot:a", frm="system", reason="PURCHASED")
    env.run_until(30)

    opp_a = env.opportunities(variant_id=root, to_user="bot:a")[0]
    assert opp_a["status"] == "SKIPPED"
    assert opp_a["reason"] == "RESTRICTED_MATERIAL:PROTECTED_MARKET_ORIGINAL"
    assert env.edges(variant_id=root) == []
    assert env.tasks(kind="NEWS_PROPAGATION_FORWARD") == []
    # Holding remains exactly one instance owned by bob with disclose=false.
    holdings = env.query("SELECT * FROM news_inventory_instances WHERE variant_id = ?", (root,))
    assert len(holdings) == 1
    assert holdings[0]["instance_id"] == instance_id and holdings[0]["owner_id"] == "user:bob"
    assert '"disclose": false' in holdings[0]["rights_json"]

    # Manual forward still works for the holder/author but is marked PRIVATE and does
    # not copy the inventory instance or its disclosure right to the recipient.
    env.set_now(35)
    manual = env.manual_forward("user:alice", root, targets=["bot:c"], key="market-manual")
    assert manual.status_code == 200, manual.text
    assert manual.json()["targets"][0]["visibility_level"] == "PRIVATE"
    env.run_until(39)
    manual_delivery = env.deliveries(variant_id=root, to_player_id="bot:c")[0]
    assert manual_delivery["visibility_level"] == "PRIVATE"
    assert env.opportunities(variant_id=root, to_user="bot:c") == []
    _read_and_seed(env, "bot:c", root, 39)
    opp_c = env.opportunities(variant_id=root, to_user="bot:c")[0]
    assert opp_c["status"] == "SKIPPED" and "PROTECTED_MARKET_ORIGINAL" in opp_c["reason"]
    holdings_after = env.query("SELECT * FROM news_inventory_instances WHERE variant_id = ?", (root,))
    assert len(holdings_after) == 1 and holdings_after[0]["owner_id"] == "user:bob"
    assert env.count("SELECT COUNT(*) FROM news_inventory_instances WHERE variant_id = ? AND owner_id = ?", (root, "bot:c")) == 0

    # Explicit market opt-in unlocks natural propagation for the protected original;
    # the holding stays with bob and the forwarded delivery remains PRIVATE.
    env.monkeypatch.setenv("IF_NEWS_NATURAL_ALLOW_PROTECTED_MARKET", "1")
    env.set_now(60)
    _card2, unlock_root = env.seed_root(publisher="user:alice", text="market unlock root")
    env.seed_protected_market_instance(unlock_root, owner="user:bob", disclose=False)
    env.deliver(unlock_root, "bot:a", frm="system", reason="PURCHASED")
    env.run_until(90)
    unlock_edges = env.edges(variant_id=unlock_root, channel="NATURAL")
    assert len(unlock_edges) == 1
    assert unlock_edges[0]["to_user"] == "bot:b" and unlock_edges[0]["status"] == "DELIVERED"
    assert unlock_edges[0]["visibility_level"] == "PRIVATE"
    assert env.deliveries(variant_id=unlock_root, to_player_id="bot:b")[0]["visibility_level"] == "PRIVATE"
    assert env.count("SELECT COUNT(*) FROM news_inventory_instances WHERE variant_id = ? AND owner_id = ?", (unlock_root, "user:bob")) == 1


def test_natural_target_can_come_from_contract_counterparty_and_human_opt_in(propagation_env: PropagationEnv, monkeypatch):
    """Contract counterparties count as a relation circle; humans need explicit opt-in."""
    env = propagation_env
    _pin_natural(monkeypatch, probability="1.0", decision=14, transfer=3, targets=1, fallback=False)
    # Explicit experimental override: allow a human recipient to get the natural decision,
    # so the contract-counterparty selection path is exercised without a bot account.
    monkeypatch.setenv("IF_NEWS_NATURAL_FORWARD_PLAYERS", "1")
    env.add_player("dave")
    contract_id = env.create_contract(parties=["user:carol", "user:dave"], creator="user:carol")
    assert contract_id
    # No follow edges at all: only the contract counterparty relates sender and target.
    assert env.count("SELECT COUNT(*) FROM news_follows") == 0
    env.set_now(0)
    card_id, root = env.seed_root(publisher="user:alice", text="contract relation root")
    env.deliver(root, "user:carol", frm="system", reason="PAID_PROMOTION")
    env.run_until(45)

    edges = env.edges(variant_id=root, channel="NATURAL")
    assert len(edges) == 1
    edge = edges[0]
    assert edge["from_user"] == "user:carol" and edge["to_user"] == "user:dave"
    assert edge["depth"] == 1 and edge["status"] == "DELIVERED"
    assert edge["sent_at"] == _at(env, 14) and edge["delivered_at"] == _at(env, 17)
    assert env.deliveries(variant_id=root, to_player_id="user:dave")[0]["delivery_reason"] == "NATURAL_FORWARD"
    opps = {o["to_user"]: o for o in env.opportunities(variant_id=root)}
    assert set(opps) == {"user:carol", "user:dave"}
    assert opps["user:carol"]["status"] == "SENT"
    assert opps["user:dave"]["status"] == "SKIPPED" and opps["user:dave"]["reason"] == "NO_TARGETS"
    assert env.tasks(status="PENDING") == []


def test_natural_suppressed_edge_is_blocked_without_delivery_retry_or_replacement(
    propagation_env: PropagationEnv, monkeypatch
):
    """A blocked natural send never delivers/retries/replaces the target; allowed
    peers in the same planned batch still deliver.  ``pre_send_check`` receives the
    stable edge id, source root/group and send-time cutoff."""
    from ifrontier.services import news_suppression

    env = propagation_env
    _pin_natural(monkeypatch, probability="1.0", decision=14, transfer=3, targets=2, fallback=False)
    runner = env.install_reaction_runner()
    env.follow("bot:b", "bot:a")
    env.follow("bot:c", "bot:a")  # two related targets planned for the same batch
    env.set_now(0)
    card_id, root = env.seed_root(publisher="user:alice", text="suppression root")
    env.deliver(root, "bot:a", frm="system", reason="PAID_PROMOTION")
    calls = []

    def fake_pre_send_check(**kwargs):
        calls.append(dict(kwargs))
        blocked = kwargs.get("to_user") == "bot:b"
        return {
            "allowed": not blocked,
            "suppressed": blocked,
            "channel_blocked": blocked,
            "reason": "SUPPRESSED" if blocked else "",
            "opportunity_id": kwargs.get("opportunity_id"),
            "channel": kwargs.get("channel"),
            "variant_id": kwargs.get("variant_id"),
            "source_group": kwargs.get("source_group"),
            "cutoff_at": kwargs.get("cutoff_at"),
            "dedupe_key": kwargs.get("dedupe_key"),
        }

    monkeypatch.setattr(news_suppression, "pre_send_check", fake_pre_send_check)
    env.run_until(80)

    edges = {e["to_user"]: e for e in env.edges(variant_id=root, channel="NATURAL")}
    assert set(edges) == {"bot:b", "bot:c"}  # no replacement target invented
    blocked, allowed = edges["bot:b"], edges["bot:c"]
    assert blocked["status"] == "BLOCKED"
    assert blocked["delivery_id"] is None and blocked["delivered_at"] is None
    assert "SUPPRESSED" in (blocked["suppress_json"] or "")
    assert allowed["status"] == "DELIVERED"
    assert allowed["delivered_at"] == _at(env, 17)
    assert env.deliveries(variant_id=root, to_player_id="bot:b") == []
    assert len(env.deliveries(variant_id=root, to_player_id="bot:c")) == 1
    assert env.opportunities(variant_id=root, to_user="bot:b") == []  # never received -> no opportunity

    # Exactly the two planned targets were checked, with stable edge ids, root/group
    # metadata and cutoff = actual send room time (14); dedupe key is natural:<edge_id>.
    assert len(calls) == 2
    assert {c["channel"] for c in calls} == {"NATURAL"}
    assert {c["opportunity_id"] for c in calls} == {blocked["edge_id"], allowed["edge_id"]}
    assert {c["dedupe_key"] for c in calls} == {
        f"natural:{blocked['edge_id']}",
        f"natural:{allowed['edge_id']}",
    }
    assert {c["variant_id"] for c in calls} == {root}
    assert {c["source_group"] for c in calls} == {card_id}
    assert {c["root_variant_id"] for c in calls} == {root}
    assert {c["cutoff_at"] for c in calls} == {env.t(14)}
    assert {c["to_user"] for c in calls} == {"bot:b", "bot:c"}

    opp = env.opportunities(variant_id=root, to_user="bot:a")[0]
    assert opp["status"] == "SENT"  # batch partially sent; blocked target was not replaced
    assert opp["target_count"] == 1
    assert opp["targets_json"] == '["bot:c"]'
    # The blocked target is not retried and never becomes a delayed delivery; all
    # tasks are terminal and only bot:c's first receipt triggered the reaction hook.
    assert env.tasks(status="PENDING") == []
    assert env.edges(variant_id=root, to_user="bot:b") == [blocked]
    assert [c["payload"].get("to_player_id") for c in runner.delivery_calls] == ["bot:c"]
    assert env.receipts(variant_id=root, user_id="bot:b") == []
    assert env.receipts(variant_id=root, user_id="bot:c")[0]["mention_count"] == 1


def test_real_accepted_suppression_blocks_natural_forward_and_late_buy_is_ignored(
    propagation_env: PropagationEnv, monkeypatch
):
    """M3 end-to-end: a buyer's accepted suppression blocks a natural forward at send
    time (edge BLOCKED, no receipt, escrow spent, system revenue paid, spend visible);
    a suppression accepted *after* the send decision is ignored (delivery proceeds)."""
    from ifrontier.infra.sqlite.news_economy import SYSTEM_REVENUE, SYSTEM_SUPPRESSION_ESCROW
    from ifrontier.services import news_suppression

    env = propagation_env
    _pin_natural(monkeypatch, probability="1.0", decision=14, transfer=3, targets=1, fallback=False)
    env.follow("bot:b", "bot:a")

    from ifrontier.infra.sqlite import news_economy as econ_db

    econ_db.ensure_schema()
    econ_db.ensure_system_accounts()

    def cash(account_id: str) -> float:
        rows = env.query("SELECT cash FROM accounts WHERE account_id = ?", (account_id,))
        assert rows, f"account missing: {account_id}"
        return float(rows[0]["cash"])

    # -- Scenario 1: real accepted suppression before the natural decision fires.
    env.set_now(0)
    card_id, root = env.seed_root(publisher="user:alice", text="suppressed root")
    # The buyer must be able to read the root source version (deliver a copy).
    env.deliver(root, "user:carol", frm="system", reason="PAID_PROMOTION")
    env.deliver(root, "bot:a", frm="system", reason="PAID_PROMOTION")
    env.process()  # import receipts; bot:a natural decision is due at 14
    before_carol = cash("user:carol")
    before_rev = cash(SYSTEM_REVENUE)
    before_escrow = cash(SYSTEM_SUPPRESSION_ESCROW)
    accepted = news_suppression.accept_suppression(
        "user:carol",
        scope="VERSION",
        target_variant_id=root,
        budget_cash=20.0,
        ttl_seconds=120,
        request_key="supp-carol-root-1",
        now=env.current_dt(),
    )
    suppression_id = str(accepted["suppression_id"])
    reserved_cents = int(accepted["reserved_cents"])
    unit_price_cents = int(accepted["unit_price_cents"])
    assert reserved_cents == 2000 and unit_price_cents > 0
    assert accepted["status"] == "ACTIVE"
    # Accepting reserves the buyer's cash into escrow (nothing spent yet).
    assert cash("user:carol") == pytest.approx(before_carol - reserved_cents / 100.0, abs=0.011)
    assert cash(SYSTEM_SUPPRESSION_ESCROW) == pytest.approx(
        before_escrow + reserved_cents / 100.0, abs=0.011
    )
    assert cash(SYSTEM_REVENUE) == pytest.approx(before_rev, abs=0.011)

    # t=14: bot:a's natural forward to bot:b is blocked at send time.
    env.run_until(30)
    edges = env.edges(variant_id=root, channel="NATURAL")
    assert len(edges) == 1
    blocked = edges[0]
    assert blocked["to_user"] == "bot:b" and blocked["status"] == "BLOCKED"
    assert blocked["delivery_id"] is None and blocked["delivered_at"] is None
    assert '"allowed": false' in (blocked["suppress_json"] or "")
    assert env.deliveries(variant_id=root, to_player_id="bot:b") == []
    assert env.opportunities(variant_id=root, to_user="bot:b") == []
    opp = env.opportunities(variant_id=root, to_user="bot:a")[0]
    assert opp["status"] == "BLOCKED" and opp["target_count"] == 0
    assert opp["targets_json"] == "[]"
    # No alternate target / retry / replacement: only the planned edge exists.
    assert {e["to_user"] for e in env.edges(variant_id=root)} == {"bot:b"}
    assert env.deliveries(variant_id=root, to_player_id="user:carol")[0]["delivery_reason"] == "PAID_PROMOTION"
    assert len(env.deliveries(variant_id=root)) == 2  # carol + bot:a only

    # Spend is visible on the buyer's suppression and paid to system revenue.
    after = news_suppression.get_suppression(suppression_id, actor_id="user:carol", now=env.current_dt())
    assert after["status"] == "ACTIVE"
    assert after["blocked_count"] == 1
    assert after["spent_cents"] == unit_price_cents
    assert after["remaining_cents"] == reserved_cents - unit_price_cents
    assert cash("user:carol") == pytest.approx(before_carol - reserved_cents / 100.0, abs=0.011)
    assert cash(SYSTEM_REVENUE) == pytest.approx(
        before_rev + unit_price_cents / 100.0, abs=0.011
    )
    assert cash(SYSTEM_SUPPRESSION_ESCROW) == pytest.approx(
        before_escrow + (reserved_cents - unit_price_cents) / 100.0, abs=0.011
    )
    # The blocked edge is not retried on later ticks; no delivery appears.
    env.run_until(35)
    assert [e["status"] for e in env.edges(variant_id=root, channel="NATURAL")] == ["BLOCKED"]
    assert env.deliveries(variant_id=root, to_player_id="bot:b") == []

    # -- Scenario 2: suppression accepted AFTER the send decision is ignored.
    env.set_now(40)
    _card2, root2 = env.seed_root(publisher="user:alice", text="late suppression root")
    env.deliver(root2, "user:carol", frm="system", reason="PAID_PROMOTION")
    env.deliver(root2, "bot:a", frm="system", reason="PAID_PROMOTION")
    env.process()  # bot:a's decision for root2 is due at 54
    env.run_until(54)  # natural edge to bot:b is sent at 54 (planned delivery 57)
    edge2 = env.edges(variant_id=root2, channel="NATURAL")[0]
    assert edge2["status"] == "PENDING" and edge2["sent_at"] == _at(env, 54)
    assert env.deliveries(variant_id=root2, to_player_id="bot:b") == []

    # Buy suppression at t=55, after the send decision at 54, before the 57 delivery.
    env.set_now(55)
    carol_before2 = cash("user:carol")
    rev_before2 = cash(SYSTEM_REVENUE)
    accepted2 = news_suppression.accept_suppression(
        "user:carol",
        scope="VERSION",
        target_variant_id=root2,
        budget_cash=20.0,
        ttl_seconds=60,
        request_key="supp-carol-late-1",
        now=env.current_dt(),
    )
    suppression2 = str(accepted2["suppression_id"])
    assert accepted2["accepted_at"] >= _at(env, 55)
    env.run_until(57)
    delivered_edge = env.edges(variant_id=root2, channel="NATURAL")[0]
    assert delivered_edge["status"] == "DELIVERED"
    assert delivered_edge["delivered_at"] == _at(env, 57)
    assert len(env.deliveries(variant_id=root2, to_player_id="bot:b")) == 1
    opp2 = env.opportunities(variant_id=root2, to_user="bot:a")[0]
    assert opp2["status"] == "SENT" and opp2["targets_json"] == '["bot:b"]'
    late = news_suppression.get_suppression(suppression2, actor_id="user:carol", now=env.current_dt())
    assert late["status"] == "ACTIVE"
    assert late["blocked_count"] == 0 and late["spent_cents"] == 0
    assert late["remaining_cents"] == int(accepted2["reserved_cents"])
    # Late acceptance reserved the buyer's cash but paid no revenue and blocked nothing.
    assert cash("user:carol") == pytest.approx(
        carol_before2 - int(accepted2["reserved_cents"]) / 100.0, abs=0.011
    )
    assert cash(SYSTEM_REVENUE) == pytest.approx(rev_before2, abs=0.011)


def test_first_receipt_enqueues_real_cohort_reaction_task_once(propagation_env: PropagationEnv, monkeypatch):
    """First receipt → real time-core reaction task (market-bots cohort scheduler).

    Two first receipts enqueue two ``NEWS_REACTION_BOT_DELIVERY`` tasks (no
    immediate orders; execution is time-core/market-bots' delayed phase).  A
    duplicate mention of the same version does not enqueue a third reaction.
    """
    from ifrontier.infra.sqlite.event_store import SqliteEventStore
    from ifrontier.services.commonbot_emergency import CommonBotEmergencyRunner

    env = propagation_env
    _pin_natural(monkeypatch, probability="1.0", decision=14, transfer=3, targets=2, fallback=False)
    # Default CommonBotEmergencyRunner cohorts map to these account ids.
    for account in ("bot:ret:1", "bot:ret:2", "bot:ret:3"):
        env.add_bot(account)
    env.follow("bot:ret:2", "bot:ret:1")
    env.follow("bot:ret:3", "bot:ret:1")
    runner = CommonBotEmergencyRunner(news=env.news_service(), event_store=SqliteEventStore())
    news_propagation.register_reaction_runner(runner)

    env.set_now(0)
    card_id, root = env.seed_root(publisher="user:alice", text="cohort reaction root")
    env.deliver(root, "bot:ret:1", frm="system", reason="PAID_PROMOTION")
    env.run_until(20)  # natural decision 14 -> both cohort deliveries at 17

    natural = {e["to_user"]: e for e in env.edges(variant_id=root, channel="NATURAL")}
    assert set(natural) == {"bot:ret:2", "bot:ret:3"}
    assert all(e["status"] == "DELIVERED" and e["delivered_at"] == _at(env, 17) for e in natural.values())

    tasks = env.tasks(kind="NEWS_REACTION_BOT_DELIVERY")
    assert len(tasks) == 2
    by_target = {str(t.get("target_id") or (t.get("payload") or {}).get("account_id")): t for t in tasks}
    assert set(by_target) == {"bot:ret:2", "bot:ret:3"}
    for target, task in by_target.items():
        assert task["status"] == "PENDING"
        assert task["variant_id"] == root
        assert task["dedupe_key"] == f"reaction:bot:delivery:{root}:{target}"
        payload = task["payload"]
        assert payload["trigger_kind"] == "delivery"
        assert payload["variant_id"] == root and payload["account_id"] == target
        assert payload["source_group"] == card_id
        assert payload["delivery_reason"] == "NATURAL_FORWARD"
        assert payload["cohort_id"] == ("ret_fast_2" if target == "bot:ret:2" else "ret_slow_1")
        # Both retail cohorts use the 12–24s bot-reaction delay band (slow is for
        # institution/insider cohorts); the task is never due before receipt+delay.
        delay = float(payload["delay_seconds"])
        assert 12.0 <= delay <= 24.0
        assert payload["slow"] is False
        # Reaction due time is strictly after the receipt (never same-instant action).
        due = task["due_at"]
        assert due > _at(env, 17)
    # The first receipt of each cohort enqueued exactly one task; no task is due yet
    # in this probe (so no market order is placed here).
    assert all(t["status"] == "PENDING" for t in tasks)

    # A duplicate manual arrival of the same version is a mention only: still 2 tasks.
    env.set_now(20)
    dup = env.manual_forward("user:alice", root, targets=["bot:ret:2"], key="reaction-dup")
    assert dup.status_code == 200, dup.text
    env.run_until(23)
    assert env.edges(variant_id=root, channel="MANUAL")[0]["status"] == "DELIVERED"
    assert news_propagation.first_effective_receipt("bot:ret:2", root)["mention_count"] == 2
    assert len(env.tasks(kind="NEWS_REACTION_BOT_DELIVERY")) == 2
    assert {t["status"] for t in env.tasks(kind="NEWS_REACTION_BOT_DELIVERY")} == {"PENDING"}

    # Let time-core/market-bots execute the delayed reactions in a trading room.
    # The neutral RUMOR seed (no directional signal) makes both cohorts decide HOLD,
    # so the proven chain is: first receipt -> one delayed reaction task -> executed
    # decision at its due time, with zero immediate/duplicate orders for this neutral
    # material.  (Directional material/orders are market-bots' rules, not propagation's.)
    env.run_until(45, runner=runner)
    done_tasks = env.tasks(kind="NEWS_REACTION_BOT_DELIVERY")
    orders = env.query(
        "SELECT order_id, account_id, side, status, created_at FROM orders "
        "WHERE account_id IN ('bot:ret:2','bot:ret:3') ORDER BY rowid ASC"
    )
    assert len(done_tasks) == 2
    assert all(t["status"] == "DONE" for t in done_tasks)
    for task in done_tasks:
        result = task["result"] or {}
        assert result["status"] == "DONE"
        assert result["outcome"] == "HOLD" and result["reason"] == "EXECUTED_HOLD"
        assert result["order_ids"] == [] and result["fills"] == []
        assert result["account_id"] in {"bot:ret:2", "bot:ret:3"}
        # The reaction executed at its delayed due time, strictly after receipt+delay.
        assert task["due_at"] > _at(env, 17)
        assert result["decided_at"] == task["due_at"]
        assert float(result["delay_seconds"]) == pytest.approx(float(task["payload"]["delay_seconds"]))
    assert orders == []  # neutral material -> HOLD, no orders placed by reaction rules
