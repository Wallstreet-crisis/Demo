"""P2 mutation billing, cumulative progress, permissions and append-only versions.

All tests run in an explicitly isolated temporary room (``mutation_env``) and
never touch the default room or real data.  Pricing is explicitly configured
per test; the design-22 default (p=1, r=2) is verified directly.
"""

from __future__ import annotations

import json
import threading
from uuid import uuid4

import pytest

from news_mutation_support import (
    DEFAULT_ACTORS,
    cash,
    count_rows,
    create_root_news,
    deliver,
    mutation_env,  # noqa: F401  (pytest fixture)
    set_pricing,
)
from ifrontier.infra.sqlite import news as news_db
from ifrontier.services.news_mutation import NewsMutationError, NewsMutationService
from ifrontier.services.news_mutation_pricing import _pricing_for


ROOT_TEXT = "本行尚未收到挤兑报告。"
CHILD1_TEXT = "本行已经收到挤兑报告。"  # 尚未 -> 已经 (2 units)
CHILD2_TEXT = "本行已经收到挤兑警报。"  # 报告 -> 警报 (2 units)
CHILD3_TEXT = "本行尚未收到挤兑警报。"  # 已经 -> 尚未 (revert first edit, 2 units)


# ---------------------------------------------------------------------------
# Pure formula / rounding / configuration
# ---------------------------------------------------------------------------


def test_pricing_formula_matches_design_table_and_integer_cents(monkeypatch):
    set_pricing(monkeypatch, p="1.0", r="2.0")
    policy = _pricing_for("MUTATE")
    cents = {n: policy.cumulative_cents(n) for n in range(0, 7)}
    assert cents == {0: 0, 1: 100, 2: 300, 3: 700, 4: 1500, 5: 3100, 6: 6300}
    # 甲一次改六字 = 63; 甲分两次各改三字 = 7 + 56 = 63.
    assert policy.cost_cents(0, 6) == 6300
    assert policy.cost_cents(0, 3) + policy.cost_cents(3, 6) == 6300
    # 甲乙各改三字 = 7 + 7 = 14 (each player's own cumulative starts at 0).
    assert policy.cost_cents(0, 3) == 700
    # 甲2 乙2 甲2 = 3 + 3 + 12 = 18 (甲 continues from 2 -> 4).
    assert policy.cost_cents(0, 2) == 300
    assert policy.cost_cents(2, 4) == 1200
    assert policy.cost_cents(0, 2) + policy.cost_cents(2, 4) == 1500
    # 六人各改一字 = 6.
    assert 6 * policy.cost_cents(0, 1) == 600
    # Cumulative total is rounded once and then subtracted: no split-rounding edge.
    set_pricing(monkeypatch, p="0.01", r="2.0")
    cent_policy = _pricing_for("MUTATE")
    assert cent_policy.first_char_cents == 1
    assert cent_policy.cumulative_cents(2) == 3
    assert cent_policy.cost_cents(0, 1) + cent_policy.cost_cents(1, 2) == 3
    # Linear fallback (legacy IF_NEWS_MUTATE_CASH_PER_CHAR + r=1).
    set_pricing(monkeypatch, p="0.5", r="1.0")
    linear = _pricing_for("MUTATE")
    assert linear.cost_cents(0, 4) == 200
    assert linear.cost_cents(4, 8) == 200
    # p=0 disables fees but keeps exact integer units; r must be >= 1.
    set_pricing(monkeypatch, p="0.0", r="2.0")
    free = _pricing_for("MUTATE")
    assert free.cumulative_cents(100) == 0
    assert free.cost_cents(0, 100) == 0
    # Legacy env is used only as the first-char price fallback.
    monkeypatch.delenv("IF_NEWS_MUTATION_FIRST_CHAR_CASH", raising=False)
    monkeypatch.setenv("IF_NEWS_MUTATE_CASH_PER_CHAR", "0.5")
    set_pricing(monkeypatch, r="1.0")
    legacy = _pricing_for("MUTATE")
    assert legacy.first_char_cents == 50
    assert legacy.cost_cents(0, 4) == 200
    # Inspection has independent config, falling back to mutation pricing.
    set_pricing(monkeypatch, p="1.0", r="2.0", inspect_p="0.5", inspect_r="2.0")
    inspect = _pricing_for("INSPECT")
    assert inspect.cost_cents(0, 2) == 150
    assert inspect.cost_cents(2, 4) == 600
    # Large n is exact arbitrary-precision integer arithmetic (no float overflow).
    set_pricing(monkeypatch, p="1.0", r="2.0")
    big = _pricing_for("MUTATE")
    assert big.cumulative_cents(64) == 100 * ((1 << 64) - 1)
    assert isinstance(big.cumulative_cents(1024), int)
    assert big.cumulative_cents(1024) > 0


def test_invalid_pricing_configuration_is_rejected(monkeypatch):
    set_pricing(monkeypatch, p="-1", r="2")
    with pytest.raises(NewsMutationError) as exc:
        _pricing_for("MUTATE")
    assert exc.value.status_code == 500
    set_pricing(monkeypatch, p="1", r="0.5")
    with pytest.raises(NewsMutationError):
        _pricing_for("MUTATE")


# ---------------------------------------------------------------------------
# Quote -> commit: visible edit units, server pricing, stable diff
# ---------------------------------------------------------------------------


def test_quote_commit_charges_visible_edit_units_and_returns_stable_diff(mutation_env):
    env = mutation_env
    svc = env.service()
    card_id, root_id = create_root_news(svc, owner="user:alice", text=ROOT_TEXT, deliver_to=["user:alice"])
    before_cash = cash("user:alice")

    # Quote does not reveal hidden truth/parent content or hidden change counts.
    quote_resp = env.client.post(
        "/news/mutations/quote",
        json={"parent_variant_id": root_id, "editor_id": "user:alice", "new_text": CHILD1_TEXT},
        headers=env.auth("user:alice"),
    )
    assert quote_resp.status_code == 200, quote_resp.text
    quote = quote_resp.json()
    assert quote["edit_units"] == 2
    assert quote["units_before"] == 0 and quote["units_after"] == 2
    assert quote["cost_cents"] == 300 and quote["cost_cash"] == 3.0
    assert quote["parent_depth"] == 0 and quote["new_depth"] == 1
    assert quote["pricing"]["first_char_cash"] == 1.0
    assert quote["pricing"]["growth_ratio"] == 2.0
    assert "尚未" not in quote_resp.text and "HIDDEN-TRUTH-MARKER" not in quote_resp.text
    assert "truth_payload" not in quote_resp.text and "risk_roll" not in quote_resp.text

    # Commit with the quote: actual cost is server-computed, not a request field.
    commit_resp = env.client.post(
        "/news/mutations/commit",
        json={
            "quote_id": quote["quote_id"],
            "editor_id": "user:alice",
            "new_text": CHILD1_TEXT,
            "max_spend_cash": 50.0,
            "spend_cash": 500.0,  # legacy client field must NOT set the charge
            "risk_roll": {"direction": "DOWN", "impact_map": {"BLUEGOLD": "DOWN"}},
        },
        headers=env.auth("user:alice", key="commit-1"),
    )
    assert commit_resp.status_code == 200, commit_resp.text
    body = commit_resp.json()
    assert body["edit_units"] == 2
    assert body["cost_cents"] == 300 and body["cost_cash"] == 3.0
    assert body["units_before"] == 0 and body["units_after"] == 2
    assert body["depth"] == 1 and body["is_rewritten"] is True
    assert body["parent_variant_id"] == root_id
    assert body["event_type"] in {"news.variant_mutated", "EventType.NEWS_VARIANT_MUTATED"}
    child1_id = body["new_variant_id"]
    assert child1_id != root_id
    assert abs(cash("user:alice") - (before_cash - 3.0)) < 1e-6
    # Only the server-priced amount was charged (not the 500 legacy value).
    assert count_rows("SELECT COUNT(*) FROM ledger_entries WHERE account_id = ?", ("user:alice",)) == 1

    # Append-only: the original version is untouched; the new version carries
    # the editor as author, the parent link and the visible diff.
    root = news_db.get_variant(root_id)
    assert root["text"] == ROOT_TEXT and root["author_id"] == "user:alice"
    assert int(root["mutation_depth"]) == 0
    child = news_db.get_variant(child1_id)
    assert child["text"] == CHILD1_TEXT and child["author_id"] == "user:alice"
    assert child["parent_variant_id"] == root_id
    assert int(child["mutation_depth"]) == 1
    assert child["truth_payload_json"] == "{}"  # hidden card truth is not copied into a child
    meta = __import__("ifrontier.infra.sqlite.news_mutation", fromlist=["get_version_meta"]).get_version_meta(child1_id)
    assert meta["edit_units"] == 2 and meta["cost_cents"] == 300
    assert meta["diff"]["edit_units"] == 2
    assert meta["diff"]["changes"] == [
        {"type": "replace", "parent": [2, 4], "child": [2, 4]}
    ]

    # Events: exactly one mutation event for this commit.
    assert count_rows("SELECT COUNT(*) FROM events WHERE event_type IN ('news.variant_mutated', 'EventType.NEWS_VARIANT_MUTATED')") == 1

    # Version detail is free: rewrite state/layers/author/diff trace known
    # without buying anything.
    detail_resp = env.client.get(
        f"/news/mutations/versions/{child1_id}?player_id=user:alice",
        headers=env.auth("user:alice"),
    )
    assert detail_resp.status_code == 200, detail_resp.text
    detail = detail_resp.json()
    assert detail["depth"] == 1
    assert detail["is_rewritten"] is True and detail["rewrite_layers"] == 1
    assert detail["issuance"] == "rewritten"
    assert detail["author_id"] == "user:alice"
    assert detail["parent"]["readable"] is True and detail["parent"]["variant_id"] == root_id
    assert detail["inspection"]["free_layers"] == [1]
    assert "HIDDEN-TRUTH-MARKER" not in detail_resp.text
    assert "truth_payload" not in detail_resp.text

    chain_resp = env.client.get(
        f"/news/mutations/versions/{child1_id}/chain?player_id=user:alice",
        headers=env.auth("user:alice"),
    )
    assert chain_resp.status_code == 200, chain_resp.text
    chain = chain_resp.json()
    assert chain["source"]["depth"] == 1 and chain["source"]["is_rewritten"] is True
    assert chain["patch_trace"][0]["layer"] == 1
    assert chain["patch_trace"][0]["free_compare"] is True
    assert chain["patch_trace"][0]["edit_units"] == 2
    assert chain["patch_trace"][0]["editor_id"] == "user:alice"
    assert [a["variant_id"] for a in chain["ancestors"]] == [root_id]
    assert chain["ancestors"][0]["text"] == ROOT_TEXT
    assert chain["provenance"]["root_variant_id"] == root_id


# ---------------------------------------------------------------------------
# 三人成虎: 甲 -> 乙 -> 甲 relay, revert, and per-version permissions
# ---------------------------------------------------------------------------


def test_three_people_relay_bills_per_player_and_keeps_every_layer(mutation_env):
    env = mutation_env
    svc = env.service()
    ms = NewsMutationService(svc)
    card_id, root_id = create_root_news(
        svc,
        owner="user:alice",
        text=ROOT_TEXT,
        deliver_to=["user:alice"],
    )
    alice0, bob0 = cash("user:alice"), cash("user:bob")

    # 甲: 尚未 -> 已经 (2 units) -> 3
    q1 = ms.quote_mutation(parent_variant_id=root_id, editor_id="user:alice", new_text=CHILD1_TEXT)
    o1 = ms.commit_mutation(editor_id="user:alice", new_text=CHILD1_TEXT, quote_id=q1["quote_id"])
    assert (q1["edit_units"], o1.cost_cents, o1.units_before, o1.units_after) == (2, 300, 0, 2)

    # 乙 receives 甲's copy and edits 报告 -> 警报 (2 units) -> 3
    deliver(svc, o1.new_variant_id, "user:bob")
    q2 = ms.quote_mutation(parent_variant_id=o1.new_variant_id, editor_id="user:bob", new_text=CHILD2_TEXT)
    o2 = ms.commit_mutation(editor_id="user:bob", new_text=CHILD2_TEXT, quote_id=q2["quote_id"])
    assert (q2["edit_units"], o2.cost_cents, o2.units_before, o2.units_after) == (2, 300, 0, 2)

    # 甲 receives 乙's copy and reverts the first edit (已经 -> 尚未), keeping
    # 乙's change: 甲's cumulative goes 2 -> 4, so the third edit costs 12.
    deliver(svc, o2.new_variant_id, "user:alice", sender="user:bob")
    q3 = ms.quote_mutation(parent_variant_id=o2.new_variant_id, editor_id="user:alice", new_text=CHILD3_TEXT)
    o3 = ms.commit_mutation(editor_id="user:alice", new_text=CHILD3_TEXT, quote_id=q3["quote_id"])
    assert (q3["edit_units"], o3.cost_cents, o3.units_before, o3.units_after) == (2, 1200, 2, 4)

    # 甲 paid 3 + 12 = 15; 乙 paid 3; total 18 (design 22 table).
    assert abs((alice0 - cash("user:alice")) - 15.0) < 1e-6
    assert abs((bob0 - cash("user:bob")) - 3.0) < 1e-6
    assert (alice0 - cash("user:alice")) + (bob0 - cash("user:bob")) == pytest.approx(18.0)

    # Four versions, depth 3; original text/author untouched; revert is still a
    # new layer and the intermediate "已经" version is preserved.
    rows = news_db.list_variants_by_card(card_id, limit=20)
    assert len(rows) == 4
    by_id = {r["variant_id"]: r for r in rows}
    assert by_id[root_id]["text"] == ROOT_TEXT and by_id[root_id]["mutation_depth"] == 0
    assert by_id[o1.new_variant_id]["text"] == CHILD1_TEXT
    assert by_id[o2.new_variant_id]["text"] == CHILD2_TEXT
    assert by_id[o3.new_variant_id]["text"] == CHILD3_TEXT
    assert int(by_id[o3.new_variant_id]["mutation_depth"]) == 3
    assert by_id[o1.new_variant_id]["author_id"] == "user:alice"
    assert by_id[o2.new_variant_id]["author_id"] == "user:bob"
    assert by_id[o3.new_variant_id]["author_id"] == "user:alice"
    assert news_db.get_variant(o2.new_variant_id)["parent_variant_id"] == o1.new_variant_id
    assert news_db.get_variant(o3.new_variant_id)["parent_variant_id"] == o2.new_variant_id

    # 甲 can read the whole chain and sees every patch layer (甲乙甲).
    chain = ms.version_chain(variant_id=o3.new_variant_id, player_id="user:alice")
    assert chain["source"]["depth"] == 3
    assert chain["state"] == {
        "is_rewritten": True,
        "mutation_depth": 3,
        "rewrite_layers": 3,
        "known_layers": 3,
        "issuance": "rewritten",
        "source_unverified": False,
    }
    assert [p["editor_id"] for p in chain["patch_trace"]] == ["user:alice", "user:bob", "user:alice"]
    assert [p["edit_units"] for p in chain["patch_trace"]] == [2, 2, 2]
    assert all(p["hidden"] is False and p["free_compare"] is True for p in chain["patch_trace"])
    assert [a["author_id"] for a in chain["ancestors"]] == ["user:alice", "user:alice", "user:bob"]

    # 乙 only holds layer 2: can read child1/child2 (both delivered) but not
    # child3; the chain of child2 shows root hidden rather than leaking it.
    bob_chain = ms.version_chain(variant_id=o2.new_variant_id, player_id="user:bob")
    assert bob_chain["source"]["depth"] == 2
    # Bob received child1, so child1 is readable; the root is hidden.
    assert [a.get("hidden") for a in bob_chain["ancestors"]] == [True, False]
    assert bob_chain["ancestors"][1]["variant_id"] == o1.new_variant_id
    assert bob_chain["ancestors"][1]["text"] == CHILD1_TEXT
    assert bob_chain["ancestors"][0] == {"hidden": True, "depth": 0}
    assert [p["layer"] for p in bob_chain["patch_trace"]] == [1, 2]
    assert bob_chain["patch_trace"][0]["hidden"] is False  # child1 -> child2
    assert bob_chain["patch_trace"][1]["hidden"] is True  # root -> child1 hidden
    bob_blob = json.dumps(bob_chain, ensure_ascii=False)
    assert "尚未" not in bob_blob
    assert "HIDDEN-TRUTH-MARKER" not in bob_blob
    with pytest.raises(NewsMutationError) as exc:
        ms.version_chain(variant_id=o3.new_variant_id, player_id="user:bob")
    assert exc.value.status_code == 404 and exc.value.detail == "variant not accessible"

    # 丙 only received the final copy: free state (rewritten, 3 layers) is
    # visible, but hidden ancestors' text/authors/lengths/diff sizes are not.
    deliver(svc, o3.new_variant_id, "user:carol")
    carol_detail = ms.version_detail(variant_id=o3.new_variant_id, player_id="user:carol")
    assert carol_detail["depth"] == 3 and carol_detail["rewrite_layers"] == 3
    assert carol_detail["issuance"] == "rewritten"
    assert carol_detail["parent"] == {"readable": False, "hidden": True}
    assert carol_detail["root"] == {"readable": False, "hidden": True}
    assert carol_detail["inspection"]["layers"] == 3
    assert carol_detail["inspection"]["free_layers"] == []
    carol_chain = ms.version_chain(variant_id=o3.new_variant_id, player_id="user:carol")
    assert [a["hidden"] for a in carol_chain["ancestors"]] == [True, True, True]
    assert [a["depth"] for a in carol_chain["ancestors"]] == [0, 1, 2]
    assert [p["hidden"] for p in carol_chain["patch_trace"]] == [True, True, True]
    assert all("edit_units" not in p for p in carol_chain["patch_trace"])
    carol_blob = json.dumps(carol_chain, ensure_ascii=False)
    # Carol's own copy visibly reads "本行尚未收到挤兑警报。" (that is the text
    # she holds); hidden ancestors' wording/authors must not appear.
    for hidden in ("已经收到", "挤兑报告", "user:bob", "HIDDEN-TRUTH-MARKER"):
        assert hidden not in carol_blob
    assert "本行尚未收到挤兑警报。" in carol_blob  # her own current copy
    assert len(carol_chain["versions"]) == 1  # only the version she holds
    assert "truth_payload" not in carol_blob and "risk_roll" not in carol_blob

    # 甲's next edit (after two edits by 甲) is priced from cumulative 4.
    deliver(svc, o3.new_variant_id, "user:alice")  # 甲 already authored it; harmless
    q4 = ms.quote_mutation(
        parent_variant_id=o3.new_variant_id,
        editor_id="user:alice",
        new_text="本行尚未收到挤兑警报！",  # 1 unit
    )
    assert q4["edit_units"] == 1
    assert q4["units_before"] == 4 and q4["units_after"] == 5
    # F(4)=15, F(5)=31 -> cost 16 (api: 1600 cents).
    assert _pricing_for("MUTATE").cost_cents(4, 5) == 1600
    assert q4["cost_cents"] == 1600


# ---------------------------------------------------------------------------
# Split edits, branches, sources and transfers
# ---------------------------------------------------------------------------


def test_split_edit_branch_and_independent_source_progress(mutation_env):
    env = mutation_env
    svc = env.service()
    card_id, root_id = create_root_news(svc, owner="user:alice", text="abcdef", deliver_to=["user:alice"])
    ms = NewsMutationService(svc)
    start = cash("user:alice")

    # Branch A: root -> "abcdeX" (1 unit) then branch B from the same root:
    # root -> "abcdXY" (2 units). Same player + same source accumulates 1 -> 3.
    o1 = ms.commit_mutation(parent_variant_id=root_id, editor_id="user:alice", new_text="abcdeX")
    assert (o1.edit_units, o1.cost_cents, o1.units_before, o1.units_after) == (1, 100, 0, 1)
    o2 = ms.commit_mutation(parent_variant_id=root_id, editor_id="user:alice", new_text="abcdXY")
    assert (o2.edit_units, o2.cost_cents, o2.units_before, o2.units_after) == (2, 600, 1, 3)
    assert o1.new_variant_id != o2.new_variant_id
    # Both children branch from the same root, both depth 1; root unchanged.
    assert news_db.get_variant(o1.new_variant_id)["parent_variant_id"] == root_id
    assert news_db.get_variant(o2.new_variant_id)["parent_variant_id"] == root_id
    assert news_db.get_variant(o1.new_variant_id)["text"] == "abcdeX"
    assert news_db.get_variant(o2.new_variant_id)["text"] == "abcdXY"
    assert news_db.get_variant(root_id)["text"] == "abcdef"
    assert abs((start - cash("user:alice")) - 7.0) < 1e-6
    # Both branches appear in the chain view (permission-filtered).
    chain = ms.version_chain(variant_id=o2.new_variant_id, player_id="user:alice")
    assert {v["variant_id"] for v in chain["versions"]} == {root_id, o1.new_variant_id, o2.new_variant_id}

    # A different card is a different file source: its cumulative restarts at 0
    # even for the same player and same edit size.
    _, root2 = create_root_news(svc, owner="user:alice", text="abcdef", deliver_to=["user:alice"])
    other = ms.commit_mutation(parent_variant_id=root2, editor_id="user:alice", new_text="abcdeZ")
    assert (other.edit_units, other.cost_cents, other.units_before) == (1, 100, 0)
    assert abs((start - cash("user:alice")) - 8.0) < 1e-6

    # Switching to a different version of the same source does not reset: edit
    # the 3-unit child further (1 unit) -> cumulative 3 -> 4, cost 12.
    o3 = ms.commit_mutation(parent_variant_id=o2.new_variant_id, editor_id="user:alice", new_text="abcdXZ")
    assert o3.parent_variant_id == o2.new_variant_id
    assert (o3.edit_units, o3.cost_cents, o3.units_before, o3.units_after) == (1, 800, 3, 4)
    assert o3.depth == 2
    # 1 + 6 + 1 + 8 = 16.
    assert abs((start - cash("user:alice")) - 16.0) < 1e-6


def test_ownership_transfer_is_not_a_rewrite_and_does_not_open_the_chain(mutation_env):
    env = mutation_env
    svc = env.service()
    card_id, root_id = create_root_news(svc, owner="user:alice", text=ROOT_TEXT, deliver_to=["user:alice"])
    ms = NewsMutationService(svc)
    alice0, bob0 = cash("user:alice"), cash("user:bob")

    child1 = ms.commit_mutation(parent_variant_id=root_id, editor_id="user:alice", new_text=CHILD1_TEXT)
    assert abs((alice0 - cash("user:alice")) - 3.0) < 1e-6
    versions_before = count_rows("SELECT COUNT(*) FROM news WHERE card_id = ? AND variant_id IS NOT NULL", (card_id,))
    mutated_before = count_rows("SELECT COUNT(*) FROM events WHERE event_type IN ('news.variant_mutated', 'EventType.NEWS_VARIANT_MUTATED')")

    # Ordinary resale/transfer: ownership moves, no new version, no depth bump.
    svc.transfer_ownership(card_id=card_id, from_user_id="user:alice", to_user_id="user:bob", transferred_by="user:alice")
    assert news_db.get_card_owner(card_id) == "user:bob"
    assert count_rows("SELECT COUNT(*) FROM news WHERE card_id = ? AND variant_id IS NOT NULL", (card_id,)) == versions_before
    assert count_rows("SELECT COUNT(*) FROM events WHERE event_type IN ('news.variant_mutated', 'EventType.NEWS_VARIANT_MUTATED')") == mutated_before
    root = news_db.get_variant(root_id)
    assert root["text"] == ROOT_TEXT and int(root["mutation_depth"]) == 0 and root["parent_variant_id"] is None

    # The new card owner can read the root (ownership) but NOT the derived
    # private child; owning the original does not open the whole chain.
    bob_detail = env.client.get(
        f"/news/mutations/versions/{root_id}?player_id=user:bob", headers=env.auth("user:bob")
    )
    assert bob_detail.status_code == 200 and bob_detail.json()["depth"] == 0
    for path in (
        f"/news/mutations/versions/{child1.new_variant_id}?player_id=user:bob",
        f"/news/mutations/versions/{child1.new_variant_id}/chain?player_id=user:bob",
    ):
        resp = env.client.get(path, headers=env.auth("user:bob"))
        assert resp.status_code == 404, resp.text
        assert resp.json()["detail"] == "variant not accessible"
        assert "已经" not in resp.text and "user:alice" not in resp.text and "HIDDEN-TRUTH-MARKER" not in resp.text
    denied_quote = env.client.post(
        "/news/mutations/quote",
        json={"parent_variant_id": child1.new_variant_id, "editor_id": "user:bob", "new_text": CHILD2_TEXT},
        headers=env.auth("user:bob"),
    )
    assert denied_quote.status_code == 404
    assert denied_quote.json()["detail"] == "parent variant not found"
    assert "已经" not in denied_quote.text

    # Bob may edit the root he owns (billed to Bob's own cumulative = 2).
    bob_quote = env.client.post(
        "/news/mutations/quote",
        json={"parent_variant_id": root_id, "editor_id": "user:bob", "new_text": "本行已经收到挤兑报告！"},
        headers=env.auth("user:bob"),
    )
    assert bob_quote.status_code == 200, bob_quote.text
    assert bob_quote.json()["edit_units"] == 3
    assert bob_quote.json()["units_before"] == 0
    # F(3)-F(0) = 7, not affected by Alice's cumulative 2 on the same source.
    assert bob_quote.json()["cost_cents"] == 700
    assert bob_quote.json()["cost_cash"] == 7.0
    assert cash("user:bob") == bob0

    # Buying the card back does not refresh Alice's progress: the next Alice
    # edit starts at cumulative 2 and costs F(4)-F(2) = 12.
    svc.transfer_ownership(card_id=card_id, from_user_id="user:bob", to_user_id="user:alice", transferred_by="user:bob")
    assert news_db.get_card_owner(card_id) == "user:alice"
    q = ms.quote_mutation(
        parent_variant_id=root_id,
        editor_id="user:alice",
        new_text="本行已经收到挤兑报告！",
    )
    assert q["units_before"] == 2 and q["units_after"] == 5
    assert q["cost_cents"] == _pricing_for("MUTATE").cost_cents(2, 5) == 2800
    # Alice can still read the root she authored even though ownership moved
    # away and back; no ownership refund/fee is involved in mutation billing.
    assert news_db.get_card_owner(card_id) == "user:alice"


def test_payer_or_secretary_fields_do_not_redirect_billing_or_refresh_progress(mutation_env):
    env = mutation_env
    svc = env.service()
    card_id, root_id = create_root_news(svc, owner="user:alice", text="abcdef", deliver_to=["user:alice"])
    alice0, bob0 = cash("user:alice"), cash("user:bob")

    # A client-supplied payment/payer account must be ignored: the actual
    # acting player (token owner) is billed and their cumulative progress grows.
    resp = env.client.post(
        "/news/mutations/commit",
        json={
            "parent_variant_id": root_id,
            "editor_id": "user:alice",
            "new_text": "abcdeX",
            "payment_account_id": "user:bob",
            "payer_account_id": "user:bob",
            "secretary_id": "user:bob",
        },
        headers=env.auth("user:alice"),
    )
    assert resp.status_code == 200, resp.text
    assert abs((alice0 - cash("user:alice")) - 1.0) < 1e-6
    assert cash("user:bob") == bob0
    assert count_rows(
        "SELECT units FROM news_mutation_progress WHERE account_id = ? AND op_type = 'MUTATE'",
        ("user:alice",),
    ) == 1
    assert count_rows(
        "SELECT COUNT(*) FROM news_mutation_progress WHERE account_id = ?", ("user:bob",)
    ) == 0

    # The same player editing through the same identity keeps accumulating
    # (here from the first child, 1 more unit -> 1 -> 2 costs 2).
    child = resp.json()["new_variant_id"]
    resp2 = env.client.post(
        "/news/mutations/commit",
        json={
            "parent_variant_id": child,
            "editor_id": "user:alice",
            "new_text": "abcdXY",
        },
        headers=env.auth("user:alice"),
    )
    assert resp2.status_code == 200, resp2.text
    body2 = resp2.json()
    assert (body2["edit_units"], body2["units_before"], body2["units_after"]) == (2, 1, 3)
    assert body2["cost_cents"] == _pricing_for("MUTATE").cost_cents(1, 3) == 600


# ---------------------------------------------------------------------------
# Quote validity, budget, idempotency, stale/concurrent quotes
# ---------------------------------------------------------------------------


def test_quote_binding_budget_expiry_and_reuse(mutation_env):
    env = mutation_env
    svc = env.service()
    _, root_id = create_root_news(svc, owner="user:alice", text=ROOT_TEXT, deliver_to=["user:alice"])
    start = cash("user:alice")

    def quote(new_text: str, actor: str = "user:alice") -> dict:
        resp = env.client.post(
            "/news/mutations/quote",
            json={"parent_variant_id": root_id, "editor_id": actor, "new_text": new_text},
            headers=env.auth(actor),
        )
        assert resp.status_code == 200, resp.text
        return resp.json()

    # 1) Text changed after quote -> rejected, no charge/version/progress.
    q = quote(CHILD1_TEXT)
    changed = env.client.post(
        "/news/mutations/commit",
        json={"quote_id": q["quote_id"], "editor_id": "user:alice", "new_text": CHILD1_TEXT + "！"},
        headers=env.auth("user:alice"),
    )
    assert changed.status_code == 409, changed.text
    assert "re-quote" in changed.json()["detail"]
    assert cash("user:alice") == start
    assert count_rows("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == 1
    assert count_rows("SELECT units FROM news_mutation_progress WHERE account_id = 'user:alice'") == 0
    # The untouched quote is still valid after the rejected attempt.
    ok = env.client.post(
        "/news/mutations/commit",
        json={"quote_id": q["quote_id"], "editor_id": "user:alice", "new_text": CHILD1_TEXT},
        headers=env.auth("user:alice"),
    )
    assert ok.status_code == 200, ok.text
    child1 = ok.json()["new_variant_id"]
    assert abs((start - cash("user:alice")) - 3.0) < 1e-6

    # 2) Budget is a ceiling only: below-quote budget is refused without
    # charge/progress; a sufficient budget charges the actual quote, not the cap.
    q_budget = env.client.post(
        "/news/mutations/quote",
        json={"parent_variant_id": child1, "editor_id": "user:alice", "new_text": CHILD2_TEXT},
        headers=env.auth("user:alice"),
    ).json()
    assert q_budget["cost_cents"] == 1200  # F(4)-F(2) = 15-3 = 12
    low = env.client.post(
        "/news/mutations/commit",
        json={
            "quote_id": q_budget["quote_id"],
            "editor_id": "user:alice",
            "new_text": CHILD2_TEXT,
            "max_spend_cash": 5.0,
        },
        headers=env.auth("user:alice"),
    )
    assert low.status_code == 400, low.text
    assert "budget" in low.json()["detail"]
    assert abs((start - cash("user:alice")) - 3.0) < 1e-6
    assert count_rows("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == 2
    high = env.client.post(
        "/news/mutations/commit",
        json={
            "quote_id": q_budget["quote_id"],
            "editor_id": "user:alice",
            "new_text": CHILD2_TEXT,
            "max_spend_cash": 100.0,
        },
        headers=env.auth("user:alice"),
    )
    assert high.status_code == 200, high.text
    assert high.json()["cost_cents"] == 1200
    assert abs((start - cash("user:alice")) - 15.0) < 1e-6  # 3 + 12, not 3 + 100
    child2 = high.json()["new_variant_id"]

    # 3) Expired quote is refused without charge.
    q_expired = env.client.post(
        "/news/mutations/quote",
        json={"parent_variant_id": child2, "editor_id": "user:alice", "new_text": CHILD3_TEXT},
        headers=env.auth("user:alice"),
    ).json()
    with env.get_connection() as conn:
        conn.execute(
            "UPDATE news_mutation_quotes SET expires_at = ? WHERE quote_id = ?",
            ("2020-01-01T00:00:00+00:00", q_expired["quote_id"]),
        )
    expired = env.client.post(
        "/news/mutations/commit",
        json={"quote_id": q_expired["quote_id"], "editor_id": "user:alice", "new_text": CHILD3_TEXT},
        headers=env.auth("user:alice"),
    )
    assert expired.status_code == 409 and "expired" in expired.json()["detail"]
    assert abs((start - cash("user:alice")) - 15.0) < 1e-6
    assert count_rows("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == 3

    # 4) Reusing an already-consumed quote with a different key is refused.
    reused = env.client.post(
        "/news/mutations/commit",
        json={"quote_id": q["quote_id"], "editor_id": "user:alice", "new_text": CHILD1_TEXT},
        headers=env.auth("user:alice", key=f"reuse-{uuid4()}"),
    )
    assert reused.status_code == 409 and "already used" in reused.json()["detail"]
    assert abs((start - cash("user:alice")) - 15.0) < 1e-6
    assert count_rows("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == 3


def test_stale_quote_after_another_edit_and_keyed_idempotency(mutation_env):
    env = mutation_env
    svc = env.service()
    _, root_id = create_root_news(svc, owner="user:alice", text="abcdef", deliver_to=["user:alice"])
    start = cash("user:alice")
    key = f"idem-{uuid4()}"

    # Keyed commit: retry replays without second charge/version; a different
    # key with the same body is a legitimate second branch and is charged.
    body = {"parent_variant_id": root_id, "editor_id": "user:alice", "new_text": "abcdeX"}
    first = env.client.post("/news/mutations/commit", json=body, headers=env.auth("user:alice", key=key))
    assert first.status_code == 200, first.text
    first_body = first.json()
    assert first.headers.get("Idempotent-Replayed") is None
    assert abs((start - cash("user:alice")) - 1.0) < 1e-6
    retry = env.client.post("/news/mutations/commit", json=body, headers=env.auth("user:alice", key=key))
    assert retry.status_code == 200, retry.text
    assert retry.headers.get("Idempotent-Replayed") == "true"
    assert retry.json() == first_body
    assert abs((start - cash("user:alice")) - 1.0) < 1e-6
    assert count_rows("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == 2

    second = env.client.post(
        "/news/mutations/commit", json=body, headers=env.auth("user:alice", key=f"other-{uuid4()}")
    )
    assert second.status_code == 200, second.text
    assert second.json()["new_variant_id"] != first_body["new_variant_id"]
    # Units go 1 -> 2; cost F(2)-F(1) = 2.
    assert second.json()["units_before"] == 1 and second.json()["units_after"] == 2
    assert second.json()["cost_cents"] == 200
    assert abs((start - cash("user:alice")) - 3.0) < 1e-6

    # Same key with a different payload conflicts without side effects.
    conflict = env.client.post(
        "/news/mutations/commit",
        json={**body, "new_text": "abcdeY"},
        headers=env.auth("user:alice", key=key),
    )
    assert conflict.status_code == 409 and "IDEMPOTENCY_KEY_CONFLICT" in conflict.json()["detail"]
    assert abs((start - cash("user:alice")) - 3.0) < 1e-6

    # Stale quote: quote against root at cumulative 2; another edit advances
    # cumulative to 3; the old quote's price is no longer valid.
    q_stale = env.client.post(
        "/news/mutations/quote",
        json={"parent_variant_id": root_id, "editor_id": "user:alice", "new_text": "abcdXY"},
        headers=env.auth("user:alice"),
    ).json()
    assert q_stale["units_before"] == 2 and q_stale["cost_cents"] == 1200  # F(4)-F(2)
    advance = env.client.post(
        "/news/mutations/commit",
        json={"parent_variant_id": root_id, "editor_id": "user:alice", "new_text": "abcdXZ", "max_spend_cash": 100.0},
        headers=env.auth("user:alice"),
    )
    assert advance.status_code == 200, advance.text
    assert advance.json()["units_after"] == 4
    assert advance.json()["cost_cents"] == 1200
    stale = env.client.post(
        "/news/mutations/commit",
        json={"quote_id": q_stale["quote_id"], "editor_id": "user:alice", "new_text": "abcdXY"},
        headers=env.auth("user:alice", key=f"stale-{uuid4()}"),
    )
    assert stale.status_code == 409, stale.text
    assert "stale" in stale.json()["detail"] or "re-quote" in stale.json()["detail"]
    # First keyed edit 1 + second-key edit 2 + advance 12 = 15; stale adds nothing.
    assert abs((start - cash("user:alice")) - 15.0) < 1e-6
    assert count_rows("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == 4


def test_concurrent_stale_quotes_charge_and_create_only_one_version(mutation_env):
    env = mutation_env
    svc = env.service()
    _, root_id = create_root_news(svc, owner="user:alice", text="abcdef", deliver_to=["user:alice"])
    start = cash("user:alice")

    quotes = []
    for _ in range(2):
        resp = env.client.post(
            "/news/mutations/quote",
            json={"parent_variant_id": root_id, "editor_id": "user:alice", "new_text": "abcdeX"},
            headers=env.auth("user:alice"),
        )
        assert resp.status_code == 200, resp.text
        quotes.append(resp.json())
    assert quotes[0]["units_before"] == quotes[1]["units_before"] == 0

    barrier = threading.Barrier(2)
    results = [None, None]

    def _worker(index: int) -> None:
        client = env.new_client()
        headers = env.auth("user:alice", key=f"concurrent-{index}-{uuid4()}")
        try:
            barrier.wait(timeout=10)
            resp = client.post(
                "/news/mutations/commit",
                json={
                    "quote_id": quotes[index]["quote_id"],
                    "editor_id": "user:alice",
                    "new_text": "abcdeX",
                },
                headers=headers,
            )
            results[index] = (resp.status_code, resp.json())
        finally:
            client.close()

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert all(not thread.is_alive() for thread in threads)
    statuses = sorted(result[0] for result in results if result is not None)
    assert statuses == [200, 409], results
    loser = next(result for result in results if result is not None and result[0] == 409)
    assert "re-quote" in loser[1]["detail"] or "already used" in loser[1]["detail"]
    # Exactly one version, one charge and one unit of progress.
    assert count_rows("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == 2
    assert count_rows("SELECT COUNT(*) FROM ledger_entries WHERE account_id = 'user:alice'") == 1
    assert abs((start - cash("user:alice")) - 1.0) < 1e-6
    assert count_rows("SELECT units FROM news_mutation_progress WHERE account_id = 'user:alice'") == 1


# ---------------------------------------------------------------------------
# No-op edits, generic errors, oversized edits
# ---------------------------------------------------------------------------


def test_no_visible_change_and_invisible_formatting_create_no_version(mutation_env):
    env = mutation_env
    svc = env.service()
    _, root_id = create_root_news(svc, owner="user:alice", text="abc", deliver_to=["user:alice"])
    start = cash("user:alice")

    for new_text in ("abc", "a\u200bb\ufeffc", "abc"):
        resp = env.client.post(
            "/news/mutations/quote",
            json={"parent_variant_id": root_id, "editor_id": "user:alice", "new_text": new_text},
            headers=env.auth("user:alice"),
        )
        assert resp.status_code == 400, resp.text
        assert "no visible change" in resp.json()["detail"]
    assert cash("user:alice") == start
    assert count_rows("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == 1
    assert count_rows("SELECT COUNT(*) FROM news_mutation_progress") == 0
    assert count_rows("SELECT COUNT(*) FROM news_mutation_quotes") == 0


def test_unauthorized_and_missing_targets_are_generic_and_non_leaking(mutation_env):
    env = mutation_env
    svc = env.service()
    _, root_id = create_root_news(svc, owner="user:alice", text=ROOT_TEXT, deliver_to=["user:alice"])
    child1 = NewsMutationService(svc).commit_mutation(
        parent_variant_id=root_id, editor_id="user:alice", new_text=CHILD1_TEXT
    )

    def assert_generic_404(resp, detail: str) -> None:
        assert resp.status_code == 404, resp.text
        assert resp.json()["detail"] == detail
        assert ROOT_TEXT not in resp.text and "已经" not in resp.text
        assert "user:alice" not in resp.text and "HIDDEN-TRUTH-MARKER" not in resp.text
        assert "truth_payload" not in resp.text and "risk_roll" not in resp.text

    # Dave has no relation to root or child.
    assert_generic_404(
        env.client.post(
            "/news/mutations/quote",
            json={"parent_variant_id": root_id, "editor_id": "user:dave", "new_text": "x"},
            headers=env.auth("user:dave"),
        ),
        "parent variant not found",
    )
    assert_generic_404(
        env.client.post(
            "/news/mutations/commit",
            json={"parent_variant_id": root_id, "editor_id": "user:dave", "new_text": "x"},
            headers=env.auth("user:dave"),
        ),
        "parent variant not found",
    )
    assert_generic_404(
        env.client.get(f"/news/mutations/versions/{root_id}?player_id=user:dave", headers=env.auth("user:dave")),
        "variant not accessible",
    )
    assert_generic_404(
        env.client.get(
            f"/news/mutations/versions/{child1.new_variant_id}?player_id=user:dave",
            headers=env.auth("user:dave"),
        ),
        "variant not accessible",
    )
    # Missing parent gets the same generic answer as an unauthorised one.
    assert_generic_404(
        env.client.post(
            "/news/mutations/quote",
            json={"parent_variant_id": "does-not-exist", "editor_id": "user:dave", "new_text": "x"},
            headers=env.auth("user:dave"),
        ),
        "parent variant not found",
    )
    # Wrong actor identity in body is rejected by authz before the service.
    spoof = env.client.post(
        "/news/mutations/quote",
        json={"parent_variant_id": root_id, "editor_id": "user:alice", "new_text": CHILD1_TEXT},
        headers=env.auth("user:dave"),
    )
    assert spoof.status_code == 403
    assert "已经" not in spoof.text

    # No state changed by the refused attempts.
    assert cash("user:alice") == 100_000.0 - 3.0
    assert count_rows("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == 2


def test_oversized_and_cumulative_limits_are_enforced_before_charging(mutation_env, monkeypatch):
    env = mutation_env
    svc = env.service()
    set_pricing(monkeypatch, p="1.0", r="2.0", max_units="3", max_total="4")
    _, root_id = create_root_news(svc, owner="user:alice", text="abcdef", deliver_to=["user:alice"])
    start = cash("user:alice")

    # 4 visible units exceeds the per-operation cap (3): rejected before quote.
    too_big = env.client.post(
        "/news/mutations/quote",
        json={"parent_variant_id": root_id, "editor_id": "user:alice", "new_text": "abWWXY"},
        headers=env.auth("user:alice"),
    )
    assert too_big.status_code == 400 and "maximum units" in too_big.json()["detail"]
    assert cash("user:alice") == start
    assert count_rows("SELECT COUNT(*) FROM news_mutation_progress") == 0

    # 3 units allowed (progress 3); a further 2 units would exceed max_total=4.
    first = env.client.post(
        "/news/mutations/commit",
        json={"parent_variant_id": root_id, "editor_id": "user:alice", "new_text": "abcXYZ"},
        headers=env.auth("user:alice"),
    )
    assert first.status_code == 200, first.text
    assert count_rows("SELECT COUNT(*) FROM news_mutation_progress WHERE account_id = 'user:alice'") == 1
    second = env.client.post(
        "/news/mutations/commit",
        json={"parent_variant_id": first.json()["new_variant_id"], "editor_id": "user:alice", "new_text": "aWWXYZ"},
        headers=env.auth("user:alice"),
    )
    assert second.status_code == 400 and "cumulative" in second.json()["detail"]
    assert cash("user:alice") == 100_000.0 - 7.0
    assert count_rows("SELECT units FROM news_mutation_progress WHERE account_id = 'user:alice'") == 3
    assert count_rows("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == 2


# ---------------------------------------------------------------------------
# Emit: parent-linked emit is billed; parent-less injection is restricted
# ---------------------------------------------------------------------------


def test_parent_linked_emit_is_billed_and_unrelated_injection_is_denied(mutation_env):
    env = mutation_env
    svc = env.service()
    card_id, root_id = create_root_news(
        svc, owner="user:alice", text=ROOT_TEXT, deliver_to=["user:alice", "user:bob"]
    )
    bob0 = cash("user:bob")

    # Bob can read the root (delivered) and emits a rewrite with a parent link:
    # this MUST go through the same billing/permission service, not a free emit.
    resp = env.client.post(
        "/news/mutations/emit",
        json={
            "card_id": card_id,
            "author_id": "user:bob",
            "text": CHILD1_TEXT,
            "parent_variant_id": root_id,
        },
        headers=env.auth("user:bob", key=f"emit-{uuid4()}"),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["billed"] is True
    assert body["event_type"] in {"news.variant_mutated", "EventType.NEWS_VARIANT_MUTATED"}
    assert body["depth"] == 1 and body["edit_units"] == 2 and body["cost_cents"] == 300
    assert body["parent_variant_id"] == root_id and body["new_variant_id"] != root_id
    assert abs((bob0 - cash("user:bob")) - 3.0) < 1e-6
    child_id = body["new_variant_id"]
    child = news_db.get_variant(child_id)
    assert child["author_id"] == "user:bob" and child["parent_variant_id"] == root_id
    assert news_db.get_variant(root_id)["text"] == ROOT_TEXT
    # Alice's card ownership and original signature are untouched; Bob does not
    # gain ownership, and Alice (owner) does not gain access to Bob's rewrite.
    assert news_db.get_card_owner(card_id) == "user:alice"
    alice_read = env.client.get(
        f"/news/mutations/versions/{child_id}?player_id=user:alice", headers=env.auth("user:alice")
    )
    assert alice_read.status_code == 404
    assert "已经" not in alice_read.text

    # A non-publisher cannot inject a free parent-less variant onto Alice's card.
    inject = env.client.post(
        "/news/mutations/emit",
        json={"card_id": card_id, "author_id": "user:bob", "text": "unrelated paid-free copy"},
        headers=env.auth("user:bob", key=f"inject-{uuid4()}"),
    )
    assert inject.status_code == 404, inject.text
    assert inject.json()["detail"] == "card not accessible"
    assert count_rows(
        "SELECT COUNT(*) FROM news WHERE card_id = ? AND text = ?", (card_id, "unrelated paid-free copy")
    ) == 0
    # Bob also cannot attach a variant to another card's hidden version.
    other_card, other_root = create_root_news(svc, owner="user:alice", text="secret other file", deliver_to=["user:alice"])
    guess = env.client.post(
        "/news/mutations/emit",
        json={
            "card_id": other_card,
            "author_id": "user:bob",
            "text": "guess-based rewrite",
            "parent_variant_id": other_root,
        },
        headers=env.auth("user:bob", key=f"guess-{uuid4()}"),
    )
    assert guess.status_code == 404 and guess.json()["detail"] == "parent variant not found"
    assert "secret other file" not in guess.text

    # The publisher may still issue the first root of a fresh (empty) card for
    # free.  Once a card already has a root, a second parent-less emit is a
    # free re-issue and is refused (billed rewrite or new card required).
    fresh_card_id, _ = svc.create_card(
        kind="RUMOR",
        image_anchor_id=None,
        image_uri=None,
        truth_payload={"note": "fresh publisher card"},
        symbols=["BLUEGOLD"],
        tags=["test"],
        actor_id="user:alice",
    )
    alice0 = cash("user:alice")
    own = env.client.post(
        "/news/mutations/emit",
        json={"card_id": fresh_card_id, "author_id": "user:alice", "text": "本行尚未收到挤兑报告。"},
        headers=env.auth("user:alice", key=f"own-first-{uuid4()}"),
    )
    assert own.status_code == 200, own.text
    own_body = own.json()
    assert own_body["billed"] is False
    assert own_body["variant_id"] != root_id
    assert own_body["depth"] == 0 and own_body["edit_units"] == 0 and own_body["cost_cents"] == 0
    assert cash("user:alice") == alice0
    assert news_db.get_variant(own_body["variant_id"])["parent_variant_id"] is None

    second_root = env.client.post(
        "/news/mutations/emit",
        json={"card_id": card_id, "author_id": "user:alice", "text": "SECOND-FREE-ROOT"},
        headers=env.auth("user:alice", key=f"own-second-{uuid4()}"),
    )
    assert second_root.status_code == 409, second_root.text
    assert "already has a published version" in second_root.json()["detail"]
    assert "SECOND-FREE-ROOT" not in second_root.text
    assert cash("user:alice") == alice0


def test_main_app_wires_new_routes_and_bills_legacy_mutate_and_parent_emit(mutation_env):
    """End-to-end through the real app: new routes + wired legacy routes."""
    env = mutation_env
    from fastapi.testclient import TestClient
    from ifrontier.app.main import app as main_app

    svc = env.service()
    card_id, root_id = create_root_news(
        svc, owner="user:alice", text="abcdef", deliver_to=["user:alice", "user:bob"]
    )
    client = TestClient(main_app)
    try:
        # New read route is mounted on the real app.
        detail = client.get(
            f"/news/mutations/versions/{root_id}?player_id=user:alice", headers=env.auth("user:alice")
        )
        assert detail.status_code == 200, detail.text
        assert detail.json()["is_rewritten"] is False
        assert detail.json()["issuance"] == "original_issuance"

        # Legacy /news/variants/mutate now uses the P2 service: 1 visible unit
        # costs 1.0 and the old response shape still carries new_variant_id.
        mutated = client.post(
            "/news/variants/mutate",
            json={"parent_variant_id": root_id, "editor_id": "user:alice", "new_text": "abcdeX"},
            headers=env.auth("user:alice", key=f"legacy-mut-{uuid4()}"),
        )
        assert mutated.status_code == 200, mutated.text
        body = mutated.json()
        assert body["edit_units"] == 1 and body["cost_cash"] == 1.0 and body["depth"] == 1
        child_id = body["new_variant_id"]
        assert news_db.get_variant(child_id)["parent_variant_id"] == root_id
        assert news_db.get_variant(child_id)["text"] == "abcdeX"

        # Legacy parent-linked /news/variants/emit is a billed rewrite, not a
        # free emit: Bob pays 1.0, gets depth 1 and a mutation event.
        bob_before = cash("user:bob")
        emitted = client.post(
            "/news/variants/emit",
            json={
                "card_id": card_id,
                "author_id": "user:bob",
                "text": "abcdeY",
                "parent_variant_id": root_id,
            },
            headers=env.auth("user:bob", key=f"legacy-emit-{uuid4()}"),
        )
        assert emitted.status_code == 200, emitted.text
        emitted_body = emitted.json()
        assert emitted_body["billed"] is True
        assert emitted_body["depth"] == 1 and emitted_body["edit_units"] == 1
        assert emitted_body["cost_cash"] == 1.0
        assert abs((bob_before - cash("user:bob")) - 1.0) < 1e-6
        emitted_child = emitted_body["variant_id"]
        assert news_db.get_variant(emitted_child)["author_id"] == "user:bob"
        assert news_db.get_variant(emitted_child)["parent_variant_id"] == root_id
        assert count_rows("SELECT COUNT(*) FROM events WHERE event_type IN ('news.variant_mutated', 'EventType.NEWS_VARIANT_MUTATED')") == 2

        # Unrelated player cannot use the old emit route to attach a variant to
        # Alice's private card/root (neither parent-linked nor parent-less).
        for payload in (
            {"card_id": card_id, "author_id": "user:dave", "text": "hijack", "parent_variant_id": root_id},
            {"card_id": card_id, "author_id": "user:dave", "text": "hijack"},
        ):
            denied = client.post(
                "/news/variants/emit", json=payload, headers=env.auth("user:dave", key=f"deny-{uuid4()}")
            )
            assert denied.status_code == 404, denied.text
            assert denied.json()["detail"] in {"parent variant not found", "card not accessible"}
            assert "abcde" not in denied.text and "user:alice" not in denied.text

        # Legacy mutate with a missing parent still answers generically.
        missing = client.post(
            "/news/variants/mutate",
            json={"parent_variant_id": "missing-parent", "editor_id": "user:alice", "new_text": "x"},
            headers=env.auth("user:alice", key=f"missing-{uuid4()}"),
        )
        assert missing.status_code == 404
        assert missing.json()["detail"] == "parent variant not found"

        # New patch route is mounted and free when both sides are readable.
        patch_quote = client.post(
            "/news/patches/quote",
            json={
                "variant_id": child_id,
                "player_id": "user:alice",
                "layer": 1,
                "window_start": 0,
                "window_length": 2,
            },
            headers=env.auth("user:alice"),
        )
        assert patch_quote.status_code == 200, patch_quote.text
        assert patch_quote.json()["free"] is True and patch_quote.json()["cost_cents"] == 0
    finally:
        client.close()
