"""M2-A small-room statistics samples: 2 bots, 6 bots, and mixed bots+humans.

Each test drives the real timed handlers (time-core queue + propagation) through
a controlled room clock, asserts structural invariants (positive delays, real
chain, one opportunity per bot+version, bounded stop, no natural opportunity
for humans), and checks the coordinator-facing ``source_observables`` numbers
used by balance-lab simulations.
"""

from __future__ import annotations

import pytest

from news_propagation_support import (  # noqa: F401 - fixture re-exported for pytest
    BASE_NOW,
    PropagationEnv,
    news_db,
    news_propagation,
    propagation_env,
)


def _pin(monkeypatch, *, decision: int = 14, transfer: int = 3) -> None:
    monkeypatch.setenv("IF_NEWS_NATURAL_FORWARD_PROBABILITY", "1.0")
    monkeypatch.setenv("IF_NEWS_NATURAL_FORWARD_DELAY_MIN", str(decision))
    monkeypatch.setenv("IF_NEWS_NATURAL_FORWARD_DELAY_MAX", str(decision))
    monkeypatch.setenv("IF_NEWS_TRANSFER_DELAY_MIN", str(transfer))
    monkeypatch.setenv("IF_NEWS_TRANSFER_DELAY_MAX", str(transfer))
    monkeypatch.setenv("IF_NEWS_NATURAL_TARGETS_MIN", "1")
    monkeypatch.setenv("IF_NEWS_NATURAL_TARGETS_MAX", "1")
    monkeypatch.setenv("IF_NEWS_NATURAL_FALLBACK_TO_REACHABLE", "0")


def _at(env: PropagationEnv, seconds: float) -> str:
    return env.t(seconds).isoformat()


def _assert_structural_invariants(env: PropagationEnv, root: str) -> None:
    """Common propagation invariants (no cycle/flood/duplicate/backfill)."""
    edges = env.edges(variant_id=root)
    delivered = [e for e in edges if e["status"] == "DELIVERED"]
    for edge in delivered:
        assert edge["delivery_id"]
        assert edge["delivered_at"] and edge["sent_at"]
        # Never back-dated: the actual receipt is at/after the planned delivery,
        # and both are at/after the send instant; delays are strictly positive.
        assert edge["delivered_at"] >= edge["planned_delivered_at"] >= edge["sent_at"]
        assert edge["delivered_at"] > edge["sent_at"]
        row = env.deliveries(variant_id=root, to_player_id=edge["to_user"])
        assert any(d["delivery_id"] == edge["delivery_id"] for d in row)
        if edge["channel"] == "NATURAL":
            assert edge["sent_at"] < edge["natural_window_end"]
    # One natural opportunity per (recipient, variant), target count bounded.
    opps = env.opportunities(variant_id=root)
    assert len({(o["to_user"], o["variant_id"]) for o in opps}) == len(opps)
    assert all(int(o["target_count"] or 0) <= 3 for o in opps)
    # A natural edge target must never re-target a person who already had a
    # PENDING/DELIVERED edge or receipt at send time; check final simple-path
    # property: no natural target appears twice as a recipient of natural edges.
    natural_targets = [e["to_user"] for e in edges if e["channel"] == "NATURAL"]
    assert len(natural_targets) == len(set(natural_targets))
    # Every batch was committed before the root window closed and delivered by
    # a real receipt; all pending time work drained.
    assert env.tasks(status="PENDING") == []
    # First receipt ledger is consistent with actual earliest delivery for everyone.
    for user in {d["to_player_id"] for d in env.deliveries(variant_id=root)}:
        first = news_propagation.first_effective_receipt(user, root)
        assert first is not None
        rows = env.deliveries(variant_id=root, to_player_id=user)
        assert first["first_delivery_id"] == rows[0]["delivery_id"]
        assert first["first_delivered_at"] == rows[0]["delivered_at"]
        assert first["mention_count"] == len(rows)
        assert news_propagation.receipt_state_for_delivery(rows[0]["delivery_id"])["is_first"] is True


def test_room_statistics_two_bots(propagation_env: PropagationEnv, monkeypatch):
    env = propagation_env
    _pin(monkeypatch, decision=14, transfer=3)
    env.follow("bot:b", "bot:a")
    env.set_now(0)
    card_id, root = env.seed_root(publisher="user:alice", text="two bot root")
    env.deliver(root, "bot:a", frm="system", reason="PAID_PROMOTION")
    env.run_until(40)

    _assert_structural_invariants(env, root)
    edges = env.edges(variant_id=root, channel="NATURAL")
    assert len(edges) == 1
    assert (edges[0]["from_user"], edges[0]["to_user"], edges[0]["depth"]) == ("bot:a", "bot:b", 1)
    assert edges[0]["sent_at"] == _at(env, 14) and edges[0]["delivered_at"] == _at(env, 17)
    assert {d["to_player_id"] for d in env.deliveries(variant_id=root)} == {"bot:a", "bot:b"}
    assert news_propagation.first_effective_receipt("bot:b", root)["first_delivered_at"] == _at(env, 17)
    opps = {o["to_user"]: o for o in env.opportunities(variant_id=root)}
    assert set(opps) == {"bot:a", "bot:b"}
    assert opps["bot:a"]["status"] == "SENT"
    assert opps["bot:b"]["status"] == "SKIPPED" and opps["bot:b"]["reason"] == "NO_TARGETS"

    obs = news_propagation.source_observables(card_id=card_id, now=env.current_dt())
    assert obs["ok"] is True and obs["view"] == "SOURCE_OBSERVABLES"
    assert obs["variant_count"] == 1 and obs["root_variant_ids"] == [root]
    assert obs["recipients"] == ["bot:a", "bot:b"]
    assert obs["recipient_count"] == 2
    assert obs["news_users_total"] == 5  # alice, carol, bot:a/b/c
    assert obs["coverage_ratio"] == 0.4
    assert obs["conflict_readers"] == [] and obs["has_conflict"] is False
    assert obs["has_multiple_versions"] is False
    assert obs["generation_totals"] == {"0": 1, "1": 1}
    assert obs["edges"] == {
        "natural": 1,
        "manual": 0,
        "blocked": 0,
        "delivered_by_generation": {"1": 1},
    }
    assert obs["natural_stop"] == {
        "statuses": {"SENT": 1, "SKIPPED": 1},
        "reasons": {"NO_TARGETS": 1},
    }
    assert obs["first_variant_wins"] == {root: 2}
    assert obs["deliveries_total"] == 2
    variant = obs["variants"][0]
    assert variant["variant_id"] == root
    assert variant["deliveries"] == 2 and variant["recipients"] == ["bot:a", "bot:b"]
    assert variant["first_receipts"] == 2 and variant["mentions_total"] == 2
    assert variant["generations"]["0"]["recipients"] == ["bot:a"]
    assert variant["generations"]["1"]["recipients"] == ["bot:b"]
    assert variant["natural_opportunities"]["statuses"] == {"SENT": 1, "SKIPPED": 1}
    assert variant["natural_opportunities"]["stop_reasons"] == {"NO_TARGETS": 1}
    assert variant["natural_window_end"] == _at(env, 180)


def test_room_statistics_six_bots(propagation_env: PropagationEnv, monkeypatch):
    env = propagation_env
    _pin(monkeypatch, decision=14, transfer=3)
    for extra in ("d", "e", "f"):
        env.add_bot(extra)
    bots = ["bot:a", "bot:b", "bot:c", "bot:d", "bot:e", "bot:f"]
    for sender, receiver in zip(bots, bots[1:]):
        env.follow(receiver, sender)
    env.set_now(0)
    card_id, root = env.seed_root(publisher="user:alice", text="six bot root")
    env.deliver(root, "bot:a", frm="system", reason="PAID_PROMOTION")
    env.run_until(115)

    _assert_structural_invariants(env, root)
    edges = env.edges(variant_id=root, channel="NATURAL")
    assert len(edges) == 5
    assert [(e["from_user"], e["to_user"], e["depth"]) for e in edges] == [
        ("bot:a", "bot:b", 1),
        ("bot:b", "bot:c", 2),
        ("bot:c", "bot:d", 3),
        ("bot:d", "bot:e", 4),
        ("bot:e", "bot:f", 5),
    ]
    # Causal chain: every hop starts from a real receipt and a prior edge; arrival
    # times strictly increase; final delivered receipt is still inside the window.
    assert edges[0]["via_delivery_id"] == env.deliveries(variant_id=root, to_player_id="bot:a")[0]["delivery_id"]
    assert edges[0]["parent_edge_id"] is None
    for prev, nxt in zip(edges, edges[1:]):
        assert nxt["parent_edge_id"] == prev["edge_id"]
        assert nxt["via_delivery_id"] == prev["delivery_id"]
        # Each hop starts only after the previous receipt plus its 14s decision delay.
        assert nxt["sent_at"] > prev["delivered_at"]
        assert nxt["delivered_at"] > prev["delivered_at"]
    assert [e["sent_at"] for e in edges] == [_at(env, s) for s in (14, 31, 48, 65, 82)]
    assert [e["delivered_at"] for e in edges] == [_at(env, s) for s in (17, 34, 51, 68, 85)]
    assert edges[-1]["delivered_at"] < edges[-1]["natural_window_end"] == _at(env, 180)
    assert {d["to_player_id"] for d in env.deliveries(variant_id=root)} == set(bots)

    opps = {o["to_user"]: o for o in env.opportunities(variant_id=root)}
    assert set(opps) == set(bots)
    assert [opps[b]["status"] for b in bots] == ["SENT"] * 5 + ["SKIPPED"]
    assert opps["bot:f"]["reason"] == "NO_TARGETS" and opps["bot:f"]["decision_at"] == _at(env, 99)
    assert all(o["reason"] == "" for o in opps.values() if o["status"] == "SENT")
    # Humans in the room never received anything and never got natural opportunities.
    for human in ("user:alice", "user:carol"):
        assert env.deliveries(variant_id=root, to_player_id=human) == []
        assert env.opportunities(variant_id=root, to_user=human) == []

    obs = news_propagation.source_observables(card_id=card_id, now=env.current_dt())
    assert obs["recipient_count"] == 6 and obs["news_users_total"] == 8
    assert obs["coverage_ratio"] == 0.75
    assert obs["deliveries_total"] == 6
    assert obs["generation_totals"] == {"0": 1, "1": 1, "2": 1, "3": 1, "4": 1, "5": 1}
    assert obs["edges"]["natural"] == 5 and obs["edges"]["manual"] == 0
    assert obs["edges"]["delivered_by_generation"] == {"1": 1, "2": 1, "3": 1, "4": 1, "5": 1}
    assert obs["natural_stop"] == {
        "statuses": {"SENT": 5, "SKIPPED": 1},
        "reasons": {"NO_TARGETS": 1},
    }
    assert obs["first_variant_wins"] == {root: 6}
    assert obs["conflict_readers"] == []
    variant = obs["variants"][0]
    assert variant["recipient_count"] == 6 and variant["mentions_total"] == 6
    assert variant["first_receipts"] == 6
    # Each generation has exactly one new recipient in this simple chain.
    assert [variant["generations"][str(g)]["count"] for g in range(6)] == [1] * 6
    assert variant["natural_opportunities"]["total"] == 6
    assert variant["natural_opportunities"]["targets_sent"] == 5
    assert variant["natural_opportunities"]["willing"] == 6


def test_room_statistics_mixed_bots_and_humans(propagation_env: PropagationEnv, monkeypatch):
    env = propagation_env
    _pin(monkeypatch, decision=14, transfer=3)
    env.add_bot("d")
    env.add_player("dave")
    env.add_player("erin")
    # Bot relay chain a -> b -> c -> d; humans participate through real deliveries
    # and manual forwarding but must never get server-driven natural opportunities.
    env.follow("bot:b", "bot:a")
    env.follow("bot:c", "bot:b")
    env.follow("bot:d", "bot:c")
    env.set_now(0)
    card_id, root = env.seed_root(publisher="user:alice", text="mixed root")
    env.deliver(root, "bot:a", frm="system", reason="PAID_PROMOTION")
    env.run_until(0)  # sync bot:a's first receipt -> opportunity due at 14

    env.set_now(5)
    env.deliver(root, "user:carol", frm="system", reason="PAID_PROMOTION")
    env.run_until(5)

    env.set_now(8)
    env.deliver(root, "user:dave", frm="system", reason="PAID_PROMOTION")
    env.run_until(8)

    env.set_now(10)
    manual = env.manual_forward("user:alice", root, targets=["user:erin"], key="mixed-manual")
    assert manual.status_code == 200, manual.text
    assert manual.json()["targets"][0]["visibility_level"] == "NORMAL"
    env.run_until(13)  # erin's manual delivery at 13; bot:a's natural decision due at 14

    env.run_until(17)  # first natural hop a -> b sent at 14, delivered at 17

    env.set_now(20)
    _c, child = env.seed_child(root, editor="user:alice", new_text="mixed child")
    env.deliver(child, "user:carol", frm="system", reason="PAID_PROMOTION")
    env.process()  # import carol's child receipt at 20; bot:b opportunity due at 31

    env.run_until(80)

    _assert_structural_invariants(env, root)
    _assert_structural_invariants(env, child)

    # Bot relay: simple chain depth 1..3, delivered inside the window.
    nat_edges = env.edges(variant_id=root, channel="NATURAL")
    assert [(e["from_user"], e["to_user"], e["depth"]) for e in nat_edges] == [
        ("bot:a", "bot:b", 1),
        ("bot:b", "bot:c", 2),
        ("bot:c", "bot:d", 3),
    ]
    assert [e["delivered_at"] for e in nat_edges] == [_at(env, 17), _at(env, 34), _at(env, 51)]
    # Manual edge to a human: real receipt at 13, depth 1, not suppressible.
    manual_edges = env.edges(variant_id=root, channel="MANUAL")
    assert len(manual_edges) == 1
    assert manual_edges[0]["from_user"] == "user:alice" and manual_edges[0]["to_user"] == "user:erin"
    assert manual_edges[0]["sent_at"] == _at(env, 10) and manual_edges[0]["delivered_at"] == _at(env, 13)
    assert manual_edges[0]["visibility_level"] == "NORMAL"
    # Human recipients: direct/seed (carol, dave) + manual (erin); child delivered to carol.
    humans = {"user:carol", "user:dave", "user:erin"}
    assert {d["to_player_id"] for d in env.deliveries(variant_id=root)} == {
        "bot:a", "bot:b", "bot:c", "bot:d",
    } | humans
    assert len(env.deliveries(variant_id=root)) == 7
    assert env.deliveries(variant_id=child, to_player_id="user:carol")[0]["delivered_at"] == _at(env, 20)
    assert env.deliveries(variant_id=child, to_player_id="bot:a") == []
    # Natural opportunities exist only for bots (one each); humans decide manually.
    opp_users = {o["to_user"] for o in env.opportunities()}
    assert opp_users == {"bot:a", "bot:b", "bot:c", "bot:d"}
    assert env.opportunities(to_user="user:carol") == []
    assert env.opportunities(to_user="user:dave") == []
    assert env.opportunities(to_user="user:erin") == []
    root_opps = {o["to_user"]: o for o in env.opportunities(variant_id=root)}
    assert [root_opps[b]["status"] for b in ("bot:a", "bot:b", "bot:c", "bot:d")] == ["SENT"] * 3 + ["SKIPPED"]
    assert root_opps["bot:d"]["reason"] == "NO_TARGETS"
    assert env.opportunities(variant_id=child) == []  # child's only reader is human carol

    # Human reader context keeps both versions; carol received root first (5) then child (20).
    cmp_resp = env.get("/news/flow/compare", actor="user:carol", params={"card_id": card_id})
    assert cmp_resp.status_code == 200, cmp_resp.text
    cmp_data = cmp_resp.json()
    assert [v["variant_id"] for v in cmp_data["variants"]] == [root, child]
    assert cmp_data["has_multiple_versions"] is True and cmp_data["has_conflict"] is True
    by_id = {v["variant_id"]: v for v in cmp_data["variants"]}
    assert by_id[root]["arrival_order"] == 1 and by_id[child]["arrival_order"] == 2
    assert by_id[child]["visible_parent_variant_id"] == root
    assert by_id[child]["visible_root_variant_id"] == root
    assert by_id[child]["first_delivered_at"] == _at(env, 20)
    assert by_id[root]["first_delivered_at"] == _at(env, 5)
    received = env.get("/news/flow/received", actor="user:carol").json()
    assert received["count"] == 2 and received["group_count"] == 1
    assert received["groups"][0]["has_multiple_versions"] is True

    # Observables for balance-lab: coverage, generations, stop reasons, conflict race.
    obs = news_propagation.source_observables(card_id=card_id, now=env.current_dt())
    assert obs["variant_count"] == 2 and obs["root_variant_ids"] == [root]
    assert obs["recipient_count"] == 7
    assert obs["news_users_total"] == 8  # alice, carol, dave, erin + bots a..d
    assert obs["coverage_ratio"] == 0.875
    assert obs["deliveries_total"] == 8  # 7 root receipts + 1 child receipt
    assert obs["generation_totals"] == {"0": 4, "1": 2, "2": 1, "3": 1}
    assert obs["edges"] == {
        "natural": 3,
        "manual": 1,
        "blocked": 0,
        "delivered_by_generation": {"1": 2, "2": 1, "3": 1},
    }
    assert obs["natural_stop"] == {
        "statuses": {"SENT": 3, "SKIPPED": 1},
        "reasons": {"NO_TARGETS": 1},
    }
    assert obs["conflict_readers"] == ["user:carol"]
    assert obs["has_conflict"] is True and obs["has_multiple_versions"] is True
    assert obs["first_variant_wins"] == {root: 7}
    assert obs["conflict_first_variant_wins"] == {root: 1}

    rv = next(v for v in obs["variants"] if v["variant_id"] == root)
    cv = next(v for v in obs["variants"] if v["variant_id"] == child)
    assert rv["recipient_count"] == 7 and rv["natural_opportunities"]["total"] == 4
    assert rv["generations"]["0"]["recipients"] == ["bot:a", "user:carol", "user:dave"]
    assert rv["generations"]["1"]["recipients"] == ["bot:b", "user:erin"]
    assert rv["generations"]["2"]["recipients"] == ["bot:c"]
    assert rv["generations"]["3"]["recipients"] == ["bot:d"]
    assert rv["edges"]["natural"] == 3 and rv["edges"]["manual"] == 1
    assert rv["natural_opportunities"]["statuses"] == {"SENT": 3, "SKIPPED": 1}
    assert rv["natural_opportunities"]["stop_reasons"] == {"NO_TARGETS": 1}
    assert cv["recipient_count"] == 1 and cv["recipients"] == ["user:carol"]
    assert cv["generations"]["0"]["recipients"] == ["user:carol"]
    assert cv["natural_opportunities"]["total"] == 0
    assert rv["text_fingerprint"] != cv["text_fingerprint"]
    # No primary content/author/truth leaks in the coordinator observables.
    import json as _json

    blob = _json.dumps(obs, ensure_ascii=False)
    assert "mixed root" not in blob and "mixed child" not in blob
    assert "author" not in blob and "truth" not in blob.replace("text_fingerprint", "")
