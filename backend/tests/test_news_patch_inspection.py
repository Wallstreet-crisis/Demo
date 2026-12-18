"""P2 paid patch inspection (查验): windows, layers, overlap, free direct compare.

Uses the isolated ``mutation_env`` room.  Hidden parents are only ever exposed
through the requested layer/window; quotes never reveal hidden lengths or diff
sizes, and the caller's own readable versions can be compared for free.
"""

from __future__ import annotations

import json
from uuid import uuid4

import pytest

from news_mutation_support import (
    cash,
    count_rows,
    create_root_news,
    deliver,
    mutation_env,  # noqa: F401  (pytest fixture)
    set_pricing,
)
from ifrontier.infra.sqlite import news_mutation as mut_db
from ifrontier.services.news_mutation import NewsMutationError, NewsMutationService
from ifrontier.services.news_mutation_pricing import _pricing_for
from ifrontier.services.news_patch import (
    PatchValidationError,
    diff_details,
    diff_summary,
    edit_distance,
    inspect_layer,
    normalize_visible_text,
    text_digest,
    visible_units,
)


ROOT_TEXT = "本行尚未收到挤兑报告。"
CHILD1_TEXT = "本行已经收到挤兑报告。"  # 尚未 -> 已经
CHILD2_TEXT = "本行已经收到挤兑警报。"  # 报告 -> 警报
CHILD3_TEXT = "本行尚未收到挤兑警报。"  # 已经 -> 尚未 (revert layer 1)


# ---------------------------------------------------------------------------
# Pure visible-text / alignment / window rules
# ---------------------------------------------------------------------------


def test_visible_normalization_and_edit_units():
    assert normalize_visible_text("a\r\nb\rc") == "a\nb\nc"
    assert normalize_visible_text("a\u200bb\ufeffc\u2060d") == "abcd"
    # Combining marks attach to their base grapheme; composed/decomposed equal.
    assert visible_units("q\u0301x") == ["q\u0301", "x"]
    assert len(visible_units("q\u0301x")) == 2
    assert edit_distance("e\u0301", "é") == 0
    assert text_digest("e\u0301") == text_digest("é")
    assert edit_distance("e\u0301", "a") == 1
    # Zero-width chars/CRLF cannot create visible edits or inflate billing.
    assert edit_distance("abc", "a\u200bb\ufeffc") == 0
    assert edit_distance("abc", "a\r\nbc") == 1  # inserted line break counts as 1
    # Design story: 尚未 -> 已经, 报告 -> 警报, and a revert still measures 2.
    assert edit_distance(ROOT_TEXT, CHILD1_TEXT) == 2
    assert edit_distance(CHILD1_TEXT, CHILD2_TEXT) == 2
    assert edit_distance(CHILD2_TEXT, CHILD3_TEXT) == 2
    # Reverting to the original wording is a 2-unit diff vs the intermediate
    # version, even though the result equals the root apart from 报告/警报.
    assert edit_distance(ROOT_TEXT, CHILD3_TEXT) == 2
    assert edit_distance("abcdef", "abcdXY") == 2
    assert edit_distance("abc", "abXYc") == 2


def test_diff_summary_is_stable_and_reports_changed_ranges():
    first = diff_summary(ROOT_TEXT, CHILD1_TEXT)
    second = diff_summary(ROOT_TEXT, CHILD1_TEXT)
    assert first == second
    assert first["edit_units"] == 2 and first["exact"] is True
    assert first["replace"] == 2 and first["insert"] == 0 and first["delete"] == 0
    assert first["changes"] == [{"type": "replace", "parent": [2, 4], "child": [2, 4]}]
    assert first["digest"] == second["digest"] and len(first["digest"]) == 64
    # A revert is a new patch trace; it does not collapse to the root diff.
    revert = diff_summary(CHILD2_TEXT, CHILD3_TEXT)
    assert revert["changes"] == [{"type": "replace", "parent": [2, 4], "child": [2, 4]}]
    assert revert["digest"] == diff_summary(ROOT_TEXT, CHILD1_TEXT)["digest"]
    insert = diff_summary("abc", "abXYc")
    assert insert["insert"] == 2 and insert["changes"][0]["type"] == "insert"
    assert insert["changes"][0]["parent"] is None
    delete = diff_summary("abcd", "ad")
    assert delete["delete"] == 2 and delete["changes"][0]["type"] == "delete"
    assert diff_summary("same", "same")["edit_units"] == 0


def test_inspect_layer_windows_layers_and_deletion_cap():
    versions = [ROOT_TEXT, CHILD1_TEXT, CHILD2_TEXT]
    # Layer 1 (child1 -> child2) at the 报告/警报 window.
    layer1 = inspect_layer(versions, 1, 8, 2)
    assert layer1["changed"] is True
    assert layer1["differences"] == [
        {"type": "replace", "before": "报告", "after": "警报", "current_range": [8, 10]}
    ]
    assert layer1["window_text"] == "警报"
    assert layer1["has_earlier_layer"] is True and layer1["has_later_layer"] is False
    assert layer1["layer_child_depth"] == 2 and layer1["layer_parent_depth"] == 1
    # A window that misses the change still reports "no change here" (still
    # valuable information and still billable on the API side).
    miss = inspect_layer(versions, 1, 0, 2)
    assert miss["changed"] is False and miss["differences"] == []
    # Layer 2 (root -> child1) at the 尚未/已经 window; the hidden child-side
    # fragment is still revealed locally, but no current_range is claimed.
    layer2 = inspect_layer(versions, 2, 2, 2)
    assert layer2["differences"] == [{"type": "replace", "before": "尚未", "after": "已经"}]
    assert "current_range" not in layer2["differences"][0]
    assert layer2["has_earlier_layer"] is False and layer2["has_later_layer"] is True
    assert layer2["layer_child_depth"] == 1
    # The same window at layer 1 does not leak layer 2's content.
    assert inspect_layer(versions, 1, 2, 2)["differences"] == []
    # Long deletion: one window can never dump the whole deleted run.
    parent = "START" + "密" * 40 + "END"
    child = "STARTEND"
    assert edit_distance(parent, child) == 40
    leak = inspect_layer([parent, child], 1, 5, 4)
    # Requested window is clamped to the 3 visible units after the seam.
    assert leak["window"] == {"start": 5, "length": 3}
    assert leak["differences"][0]["type"] == "delete"
    assert leak["differences"][0]["after"] == ""
    assert len(leak["differences"][0]["before"]) == 3
    assert leak["truncated"] is True
    four = inspect_layer([parent, child], 1, 4, 4)
    assert four["window"]["length"] == 4
    assert four["differences"][0]["before"] == "密" * 4
    assert four["truncated"] is True
    assert "密" * 40 not in json.dumps(four, ensure_ascii=False)
    # A window starting at the seam includes the deletion; a window far after
    # the seam does not.
    assert inspect_layer([parent, child], 1, 5, 1)["differences"][0]["type"] == "delete"
    assert inspect_layer([parent, child], 1, 7, 1)["differences"] == []
    # Insertions appear as before="" after="...".
    inserted = inspect_layer(["abc", "abXYc"], 1, 0, 5)
    assert inserted["differences"] == [
        {"type": "insert", "before": "", "after": "XY", "current_range": [2, 4]}
    ]
    # Validation: bad layer/window values are refused before any lookup.
    for kwargs in (
        {"layer": 0, "window_start": 0, "window_length": 2},
        {"layer": 3, "window_start": 0, "window_length": 2},
        {"layer": 1, "window_start": -1, "window_length": 2},
        {"layer": 1, "window_start": 0, "window_length": 0},
        {"layer": 1, "window_start": 99, "window_length": 2},
        {"layer": 1, "window_start": 0, "window_length": 33},
    ):
        with pytest.raises(PatchValidationError):
            inspect_layer(versions, **kwargs)
    # Free full compare (both versions readable) is uncapped.
    details = diff_details(parent, child)
    assert details["changed"] is True
    assert details["truncated"] is False
    assert details["differences"][0]["before"] == "密" * 40
    assert details["summary"]["edit_units"] == 40


# ---------------------------------------------------------------------------
# Paid layer inspection over the API
# ---------------------------------------------------------------------------


def _build_hidden_chain(env):
    """root(alice) -> child1(alice) -> child2(bob); Carol only holds child2."""
    svc = env.service()
    ms = NewsMutationService(svc)
    _, root_id = create_root_news(svc, owner="user:alice", text=ROOT_TEXT, deliver_to=["user:alice"])
    child1 = ms.commit_mutation(parent_variant_id=root_id, editor_id="user:alice", new_text=CHILD1_TEXT)
    deliver(svc, child1.new_variant_id, "user:bob", sender="user:alice")
    child2 = ms.commit_mutation(parent_variant_id=child1.new_variant_id, editor_id="user:bob", new_text=CHILD2_TEXT)
    deliver(svc, child2.new_variant_id, "user:carol", sender="user:bob")
    return svc, ms, root_id, child1.new_variant_id, child2.new_variant_id


def test_paid_inspection_quote_commit_repeat_overlap_and_hidden_layers(mutation_env):
    env = mutation_env
    svc, ms, root_id, child1_id, child2_id = _build_hidden_chain(env)
    carol0 = cash("user:carol")

    # Free rewrite state and hidden-ancestor redaction for Carol.
    detail_resp = env.client.get(
        f"/news/mutations/versions/{child2_id}?player_id=user:carol", headers=env.auth("user:carol")
    )
    assert detail_resp.status_code == 200, detail_resp.text
    detail = detail_resp.json()
    assert detail["depth"] == 2 and detail["rewrite_layers"] == 2 and detail["is_rewritten"] is True
    assert detail["issuance"] == "rewritten"
    assert detail["parent"] == {"readable": False, "hidden": True}
    assert detail["root"] == {"readable": False, "hidden": True}
    assert detail["inspection"]["layers"] == 2 and detail["inspection"]["free_layers"] == []
    assert "报告" not in detail_resp.text and "尚未" not in detail_resp.text
    # The current editor's name is visible; hidden ancestors' authors and the
    # hidden parent's opaque variant id are not.
    assert "user:alice" not in detail_resp.text
    assert "parent_variant_id" in detail and detail["parent_variant_id"] is None
    assert "HIDDEN-TRUTH-MARKER" not in detail_resp.text

    chain_resp = env.client.get(
        f"/news/mutations/versions/{child2_id}/chain?player_id=user:carol", headers=env.auth("user:carol")
    )
    assert chain_resp.status_code == 200
    chain = chain_resp.json()
    assert [a["hidden"] for a in chain["ancestors"]] == [True, True]
    assert [p["hidden"] for p in chain["patch_trace"]] == [True, True]
    assert all("edit_units" not in p for p in chain["patch_trace"])
    assert len(chain["versions"]) == 1
    assert "报告" not in chain_resp.text and "尚未" not in chain_resp.text

    # Quote layer 1 (child1 -> child2) at the visible 报告/警报 window.
    q1_resp = env.client.post(
        "/news/patches/quote",
        json={"variant_id": child2_id, "player_id": "user:carol", "layer": 1, "window_start": 8, "window_length": 2},
        headers=env.auth("user:carol"),
    )
    assert q1_resp.status_code == 200, q1_resp.text
    q1 = q1_resp.json()
    assert q1["free"] is False and q1["replayed"] is False
    assert q1["edit_units"] == 2
    assert q1["units_before"] == 0 and q1["units_after"] == 2
    assert q1["cost_cents"] == 300 and q1["cost_cash"] == 3.0
    assert q1["window"] == {"start": 8, "length": 2}
    assert q1["has_earlier_layer"] is True and q1["has_later_layer"] is False
    # Quote reveals no hidden parent text, author, length or diff count.
    for needle in ("报告", "尚未", "user:alice", "user:bob", "HIDDEN-TRUTH-MARKER"):
        assert needle not in q1_resp.text

    first = env.client.post(
        "/news/patches/commit",
        json={
            "quote_id": q1["quote_id"],
            "variant_id": child2_id,
            "player_id": "user:carol",
            "layer": 1,
            "window_start": 8,
            "window_length": 2,
        },
        headers=env.auth("user:carol", key=f"inspect-{uuid4()}"),
    )
    assert first.status_code == 200, first.text
    first_body = first.json()
    assert first_body["free"] is False and first_body["replayed"] is False
    assert first_body["differences"] == [
        {"type": "replace", "before": "报告", "after": "警报", "current_range": [8, 10]}
    ]
    assert first_body["units_charged"] == 2
    assert first_body["units_before"] == 0 and first_body["units_after"] == 2
    assert first_body["cost_cents"] == 300
    assert first_body["has_earlier_layer"] is True
    assert abs((carol0 - cash("user:carol")) - 3.0) < 1e-6
    assert "尚未" not in first.text and "user:alice" not in first.text
    assert count_rows("SELECT units FROM news_mutation_progress WHERE account_id = 'user:carol' AND op_type = 'INSPECT'") == 2
    # Inspection progress is separate from mutation progress.
    assert count_rows("SELECT COUNT(*) FROM news_mutation_progress WHERE account_id = 'user:carol' AND op_type = 'MUTATE'") == 0

    # Re-viewing the exact purchased window is free (no quote needed, no charge).
    repeat = env.client.post(
        "/news/patches/commit",
        json={"variant_id": child2_id, "player_id": "user:carol", "layer": 1, "window_start": 8, "window_length": 2},
        headers=env.auth("user:carol"),
    )
    assert repeat.status_code == 200, repeat.text
    rep = repeat.json()
    assert rep["replayed"] is True and rep["cost_cents"] == 0 and rep["units_charged"] == 0
    assert rep["differences"] == first_body["differences"]
    assert abs((carol0 - cash("user:carol")) - 3.0) < 1e-6
    assert count_rows("SELECT COUNT(*) FROM ledger_entries WHERE account_id = 'user:carol'") == 1
    assert count_rows("SELECT units FROM news_mutation_progress WHERE account_id = 'user:carol' AND op_type = 'INSPECT'") == 2
    # A new quote for the same already-bought window also prices 0.
    q_again = env.client.post(
        "/news/patches/quote",
        json={"variant_id": child2_id, "player_id": "user:carol", "layer": 1, "window_start": 8, "window_length": 2},
        headers=env.auth("user:carol"),
    ).json()
    assert q_again["replayed"] is True and q_again["edit_units"] == 0 and q_again["cost_cents"] == 0

    # Overlapping window [7, 10): only position 7 is new -> 1 unit, cost
    # F(3) - F(2) = 4; the whole window is returned because 8/9 were bought.
    q2_resp = env.client.post(
        "/news/patches/quote",
        json={"variant_id": child2_id, "player_id": "user:carol", "layer": 1, "window_start": 7, "window_length": 3},
        headers=env.auth("user:carol"),
    )
    assert q2_resp.status_code == 200, q2_resp.text
    q2 = q2_resp.json()
    assert q2["edit_units"] == 1 and q2["units_before"] == 2 and q2["units_after"] == 3
    assert q2["cost_cents"] == 400
    overlap = env.client.post(
        "/news/patches/commit",
        json={
            "quote_id": q2["quote_id"],
            "variant_id": child2_id,
            "player_id": "user:carol",
            "layer": 1,
            "window_start": 7,
            "window_length": 3,
        },
        headers=env.auth("user:carol"),
    )
    assert overlap.status_code == 200, overlap.text
    ov = overlap.json()
    assert ov["units_charged"] == 1 and ov["units_before"] == 2 and ov["units_after"] == 3
    assert ov["cost_cents"] == 400
    assert ov["differences"] == [
        {"type": "replace", "before": "报告", "after": "警报", "current_range": [8, 10]}
    ]
    assert ov["window"] == {"start": 7, "length": 3}
    assert abs((carol0 - cash("user:carol")) - 7.0) < 1e-6

    # Same window, one layer deeper: a new investigation (layer 2 = root ->
    # child1). Only this layer's fragments ("尚未" -> "已经") are returned.
    q3_resp = env.client.post(
        "/news/patches/quote",
        json={"variant_id": child2_id, "player_id": "user:carol", "layer": 2, "window_start": 2, "window_length": 2},
        headers=env.auth("user:carol"),
    )
    assert q3_resp.status_code == 200, q3_resp.text
    q3 = q3_resp.json()
    assert q3["edit_units"] == 2 and q3["units_before"] == 3 and q3["units_after"] == 5
    assert q3["cost_cents"] == 2400  # F(5)-F(3) = 31 - 7
    assert q3["has_earlier_layer"] is False and q3["has_later_layer"] is True
    for needle in ("报告", "警报", "user:alice", "user:bob"):
        assert needle not in q3_resp.text
    deeper = env.client.post(
        "/news/patches/commit",
        json={
            "quote_id": q3["quote_id"],
            "variant_id": child2_id,
            "player_id": "user:carol",
            "layer": 2,
            "window_start": 2,
            "window_length": 2,
        },
        headers=env.auth("user:carol"),
    )
    assert deeper.status_code == 200, deeper.text
    deep = deeper.json()
    assert deep["differences"] == [{"type": "replace", "before": "尚未", "after": "已经"}]
    assert deep["units_charged"] == 2 and deep["cost_cents"] == 2400
    assert deep["has_earlier_layer"] is False and deep["has_later_layer"] is True
    assert "报告" not in deeper.text and "警报" not in deeper.text
    assert "HIDDEN-TRUTH-MARKER" not in deeper.text
    assert abs((carol0 - cash("user:carol")) - 31.0) < 1e-6

    # Paid result/coverage records exist and layer 1's window remains free.
    assert count_rows("SELECT COUNT(*) FROM news_patch_inspections WHERE account_id = 'user:carol'") == 3
    assert count_rows("SELECT COUNT(*) FROM news_patch_coverage WHERE account_id = 'user:carol' AND layer = 1") >= 2
    layer1_repeat = env.client.post(
        "/news/patches/commit",
        json={"variant_id": child2_id, "player_id": "user:carol", "layer": 1, "window_start": 8, "window_length": 2},
        headers=env.auth("user:carol"),
    )
    assert layer1_repeat.status_code == 200 and layer1_repeat.json()["cost_cents"] == 0
    assert abs((carol0 - cash("user:carol")) - 31.0) < 1e-6


def test_free_direct_compare_when_actor_holds_both_sides(mutation_env):
    env = mutation_env
    svc, ms, root_id, child1_id, child2_id = _build_hidden_chain(env)
    # Bob authored child2 and received child1 -> both sides of layer 1 are
    # readable, so the comparison is free; root remains hidden, so layer 2 is
    # still a paid investigation.
    bob0 = cash("user:bob")
    q1 = env.client.post(
        "/news/patches/quote",
        json={"variant_id": child2_id, "player_id": "user:bob", "layer": 1, "window_start": 8, "window_length": 2},
        headers=env.auth("user:bob"),
    )
    assert q1.status_code == 200, q1.text
    q1_body = q1.json()
    assert q1_body["free"] is True
    assert q1_body["edit_units"] == 0 and q1_body["cost_cents"] == 0
    assert q1_body["units_before"] == 0 and q1_body["units_after"] == 0
    free_view = env.client.post(
        "/news/patches/commit",
        json={"variant_id": child2_id, "player_id": "user:bob", "layer": 1, "window_start": 8, "window_length": 2},
        headers=env.auth("user:bob"),
    )
    assert free_view.status_code == 200, free_view.text
    fv = free_view.json()
    assert fv["free"] is True and fv["cost_cents"] == 0 and fv["units_charged"] == 0
    assert fv["differences"] == [
        {"type": "replace", "before": "报告", "after": "警报", "current_range": [8, 10]}
    ]
    assert cash("user:bob") == bob0
    assert count_rows("SELECT COUNT(*) FROM news_patch_inspections WHERE account_id = 'user:bob'") == 0
    assert count_rows("SELECT COUNT(*) FROM news_mutation_progress WHERE account_id = 'user:bob' AND op_type = 'INSPECT'") == 0

    # Layer 2 needs the hidden root -> paid 3.00 (bob's inspection progress 0 -> 2).
    q2 = env.client.post(
        "/news/patches/quote",
        json={"variant_id": child2_id, "player_id": "user:bob", "layer": 2, "window_start": 2, "window_length": 2},
        headers=env.auth("user:bob"),
    ).json()
    assert q2["free"] is False and q2["edit_units"] == 2 and q2["cost_cents"] == 300
    paid = env.client.post(
        "/news/patches/commit",
        json={
            "quote_id": q2["quote_id"],
            "variant_id": child2_id,
            "player_id": "user:bob",
            "layer": 2,
            "window_start": 2,
            "window_length": 2,
        },
        headers=env.auth("user:bob"),
    )
    assert paid.status_code == 200, paid.text
    assert paid.json()["differences"] == [{"type": "replace", "before": "尚未", "after": "已经"}]
    assert paid.json()["cost_cents"] == 300
    assert abs((bob0 - cash("user:bob")) - 3.0) < 1e-6


def test_revert_chain_reveals_each_layer_only_at_its_own_price(mutation_env):
    env = mutation_env
    svc = env.service()
    ms = NewsMutationService(svc)
    _, root_id = create_root_news(svc, owner="user:alice", text=ROOT_TEXT, deliver_to=["user:alice"])
    child1 = ms.commit_mutation(parent_variant_id=root_id, editor_id="user:alice", new_text=CHILD1_TEXT)
    deliver(svc, child1.new_variant_id, "user:bob")
    child2 = ms.commit_mutation(parent_variant_id=child1.new_variant_id, editor_id="user:bob", new_text=CHILD2_TEXT)
    deliver(svc, child2.new_variant_id, "user:alice", sender="user:bob")
    child3 = ms.commit_mutation(parent_variant_id=child2.new_variant_id, editor_id="user:alice", new_text=CHILD3_TEXT)
    # Carol only holds the final reverted copy; 3 hidden layers.
    deliver(svc, child3.new_variant_id, "user:carol")
    carol0 = cash("user:carol")
    variant = child3.new_variant_id

    def inspect(layer: int, start: int, length: int, expected_cost: int):
        before = cash("user:carol")
        quote = env.client.post(
            "/news/patches/quote",
            json={"variant_id": variant, "player_id": "user:carol", "layer": layer, "window_start": start, "window_length": length},
            headers=env.auth("user:carol"),
        )
        assert quote.status_code == 200, quote.text
        body = env.client.post(
            "/news/patches/commit",
            json={
                "quote_id": quote.json()["quote_id"],
                "variant_id": variant,
                "player_id": "user:carol",
                "layer": layer,
                "window_start": start,
                "window_length": length,
            },
            headers=env.auth("user:carol"),
        )
        assert body.status_code == 200, body.text
        assert before - cash("user:carol") == pytest.approx(expected_cost / 100.0)
        return body.json()

    # Layer 1 = 已经 -> 尚未 (the revert); 2 units, 3.00.
    l1 = inspect(1, 2, 2, 300)
    assert l1["differences"] == [
        {"type": "replace", "before": "已经", "after": "尚未", "current_range": [2, 4]}
    ]
    assert l1["has_earlier_layer"] is True and l1["has_later_layer"] is False
    # Layer 2 = 报告 -> 警报; 2 units, cumulative 2 -> 4, cost 12.00.
    l2 = inspect(2, 8, 2, 1200)
    assert l2["differences"] == [{"type": "replace", "before": "报告", "after": "警报"}]
    assert l2["has_earlier_layer"] is True and l2["has_later_layer"] is True
    # Layer 3 = 尚未 -> 已经 (the original edit); cumulative 4 -> 6, cost 48.00.
    l3 = inspect(3, 2, 2, 4800)
    assert l3["differences"] == [{"type": "replace", "before": "尚未", "after": "已经"}]
    assert l3["has_earlier_layer"] is False and l3["has_later_layer"] is True
    # F(6) = 63: 3 + 12 + 48 = 63 (same total as one six-unit inspection).
    assert abs((carol0 - cash("user:carol")) - 63.0) < 1e-6
    assert count_rows("SELECT units FROM news_mutation_progress WHERE account_id = 'user:carol' AND op_type = 'INSPECT'") == 6
    # Responses expose only the queried layer/window; no hidden full text.
    assert "已经收到挤兑报告" not in json.dumps([l1, l2, l3], ensure_ascii=False)
    assert "HIDDEN-TRUTH-MARKER" not in json.dumps([l1, l2, l3], ensure_ascii=False)


def test_paid_inspection_caps_long_deleted_hidden_run(mutation_env):
    env = mutation_env
    svc = env.service()
    root_text = "START" + "密" * 40 + "END"
    child_text = "STARTEND"
    _, root_id = create_root_news(svc, owner="user:alice", text=root_text, deliver_to=["user:alice"])
    # Internal low-level fixture: a 40-unit rewrite would be deliberately
    # unaffordable under cumulative pricing; the inspection under test is what
    # matters here, so the version is authored without billing.
    child_id, _ = svc.mutate_variant(
        parent_variant_id=root_id, editor_id="user:alice", new_text=child_text
    )
    # Bob only holds the shortened child; the 40-unit deletion is hidden.
    deliver(svc, child_id, "user:bob")
    bob0 = cash("user:bob")
    # Window [4, 8) includes the deletion seam at child position 5.
    quote = env.client.post(
        "/news/patches/quote",
        json={"variant_id": child_id, "player_id": "user:bob", "layer": 1, "window_start": 4, "window_length": 4},
        headers=env.auth("user:bob"),
    )
    assert quote.status_code == 200, quote.text
    assert quote.json()["edit_units"] == 4 and quote.json()["cost_cents"] == 1500
    assert "密" not in quote.text
    resp = env.client.post(
        "/news/patches/commit",
        json={
            "quote_id": quote.json()["quote_id"],
            "variant_id": child_id,
            "player_id": "user:bob",
            "layer": 1,
            "window_start": 4,
            "window_length": 4,
        },
        headers=env.auth("user:bob"),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["differences"] == [
        {"type": "delete", "before": "密" * 4, "after": "", "current_range": [5, 5]}
    ]
    assert body["truncated"] is True
    assert "密" * 5 not in resp.text
    assert "密" * 40 not in resp.text
    assert body["window"] == {"start": 4, "length": 4}
    assert abs((bob0 - cash("user:bob")) - 15.0) < 1e-6
    # A second window reveals at most its own budget, never the whole run.
    second = env.client.post(
        "/news/patches/commit",
        json={"variant_id": child_id, "player_id": "user:bob", "layer": 1, "window_start": 5, "window_length": 2},
        headers=env.auth("user:bob"),
    )
    assert second.status_code == 200, second.text
    assert len(second.json()["differences"][0]["before"]) == 2
    assert "密" * 40 not in second.text


def test_inspection_permission_window_and_quote_validation(mutation_env, monkeypatch):
    env = mutation_env
    svc, ms, root_id, child1_id, child2_id = _build_hidden_chain(env)
    carol0 = cash("user:carol")

    # Unrelated Dave (and Carol for an unread version) gets a generic 404.
    for player, variant in (("user:dave", child2_id), ("user:dave", child1_id), ("user:carol", child1_id)):
        for path, body in (
            ("/news/patches/quote", {"variant_id": variant, "player_id": player, "layer": 1, "window_start": 0, "window_length": 2}),
            ("/news/patches/commit", {"variant_id": variant, "player_id": player, "layer": 1, "window_start": 0, "window_length": 2}),
        ):
            resp = env.client.post(path, json=body, headers=env.auth(player))
            assert resp.status_code == 404, (path, player, resp.text)
            assert resp.json()["detail"] == "variant not accessible"
            assert "报告" not in resp.text and "尚未" not in resp.text and "user:alice" not in resp.text
    # Missing variant gets the same generic answer.
    missing = env.client.post(
        "/news/patches/quote",
        json={"variant_id": "missing-variant", "player_id": "user:carol", "layer": 1, "window_start": 0, "window_length": 2},
        headers=env.auth("user:carol"),
    )
    assert missing.status_code == 404 and missing.json()["detail"] == "variant not accessible"

    # Invalid layers/windows are client errors without side effects.
    invalid_quotes = [
        {"layer": 0, "window_start": 0, "window_length": 2},
        {"layer": 3, "window_start": 0, "window_length": 2},
        {"layer": 1, "window_start": -1, "window_length": 2},
        {"layer": 1, "window_start": 0, "window_length": 0},
        {"layer": 1, "window_start": 99, "window_length": 2},
    ]
    for fields in invalid_quotes:
        resp = env.client.post(
            "/news/patches/quote",
            json={"variant_id": child2_id, "player_id": "user:carol", **fields},
            headers=env.auth("user:carol"),
        )
        assert resp.status_code == 400, (fields, resp.text)
    set_pricing(monkeypatch, max_window="4")
    over = env.client.post(
        "/news/patches/quote",
        json={"variant_id": child2_id, "player_id": "user:carol", "layer": 1, "window_start": 0, "window_length": 5},
        headers=env.auth("user:carol"),
    )
    assert over.status_code == 400 and "maximum length" in over.json()["detail"]
    set_pricing(monkeypatch, max_window="32")
    assert cash("user:carol") == carol0
    assert count_rows("SELECT COUNT(*) FROM news_patch_inspections") == 0
    assert count_rows("SELECT COUNT(*) FROM news_mutation_progress WHERE op_type = 'INSPECT'") == 0

    # Expired quote.
    q_exp = env.client.post(
        "/news/patches/quote",
        json={"variant_id": child2_id, "player_id": "user:carol", "layer": 1, "window_start": 8, "window_length": 2},
        headers=env.auth("user:carol"),
    ).json()
    with env.get_connection() as conn:
        conn.execute(
            "UPDATE news_mutation_quotes SET expires_at = ? WHERE quote_id = ?",
            ("2020-01-01T00:00:00+00:00", q_exp["quote_id"]),
        )
    expired = env.client.post(
        "/news/patches/commit",
        json={
            "quote_id": q_exp["quote_id"],
            "variant_id": child2_id,
            "player_id": "user:carol",
            "layer": 1,
            "window_start": 8,
            "window_length": 2,
        },
        headers=env.auth("user:carol", key=f"exp-{uuid4()}"),
    )
    assert expired.status_code == 409 and "expired" in expired.json()["detail"]
    assert cash("user:carol") == carol0

    # Changed window with the old quote is a mismatch; nothing is charged.
    q_win = env.client.post(
        "/news/patches/quote",
        json={"variant_id": child2_id, "player_id": "user:carol", "layer": 1, "window_start": 8, "window_length": 2},
        headers=env.auth("user:carol"),
    ).json()
    mismatch = env.client.post(
        "/news/patches/commit",
        json={
            "quote_id": q_win["quote_id"],
            "variant_id": child2_id,
            "player_id": "user:carol",
            "layer": 1,
            "window_start": 8,
            "window_length": 1,
        },
        headers=env.auth("user:carol", key=f"mis-{uuid4()}"),
    )
    assert mismatch.status_code == 409, mismatch.text
    assert "re-quote" in mismatch.json()["detail"] or "stale" in mismatch.json()["detail"]
    assert cash("user:carol") == carol0
    assert count_rows("SELECT COUNT(*) FROM news_patch_inspections") == 0

    # Budget below quote: refused, no charge/coverage; same quote then succeeds.
    low = env.client.post(
        "/news/patches/commit",
        json={
            "quote_id": q_win["quote_id"],
            "variant_id": child2_id,
            "player_id": "user:carol",
            "layer": 1,
            "window_start": 8,
            "window_length": 2,
            "max_spend_cash": 1.0,
        },
        headers=env.auth("user:carol", key=f"low-{uuid4()}"),
    )
    assert low.status_code == 400 and "budget" in low.json()["detail"]
    assert cash("user:carol") == carol0
    assert count_rows("SELECT COUNT(*) FROM news_mutation_progress WHERE account_id = 'user:carol' AND op_type = 'INSPECT'") == 0
    paid = env.client.post(
        "/news/patches/commit",
        json={
            "quote_id": q_win["quote_id"],
            "variant_id": child2_id,
            "player_id": "user:carol",
            "layer": 1,
            "window_start": 8,
            "window_length": 2,
            "max_spend_cash": 100.0,
        },
        headers=env.auth("user:carol", key=f"paid-{uuid4()}"),
    )
    assert paid.status_code == 200, paid.text
    assert paid.json()["cost_cents"] == 300
    assert abs((carol0 - cash("user:carol")) - 3.0) < 1e-6

    # Stale quote: quote at progress 2, buy a different window (progress -> 3),
    # then the old window/quote no longer matches the current price.
    q_stale = env.client.post(
        "/news/patches/quote",
        json={"variant_id": child2_id, "player_id": "user:carol", "layer": 1, "window_start": 4, "window_length": 2},
        headers=env.auth("user:carol"),
    ).json()
    assert q_stale["units_before"] == 2 and q_stale["cost_cents"] == 1200
    other = env.client.post(
        "/news/patches/commit",
        json={"variant_id": child2_id, "player_id": "user:carol", "layer": 1, "window_start": 5, "window_length": 2},
        headers=env.auth("user:carol", key=f"other-{uuid4()}"),
    )
    assert other.status_code == 200, other.text
    assert other.json()["units_after"] == 4
    stale = env.client.post(
        "/news/patches/commit",
        json={
            "quote_id": q_stale["quote_id"],
            "variant_id": child2_id,
            "player_id": "user:carol",
            "layer": 1,
            "window_start": 4,
            "window_length": 2,
        },
        headers=env.auth("user:carol", key=f"stale-{uuid4()}"),
    )
    assert stale.status_code == 409, stale.text
    assert "stale" in stale.json()["detail"] or "re-quote" in stale.json()["detail"]
    # The other window [5,7) is disjoint from [8,10): 2 new units, cumulative
    # 2 -> 4, cost 12.  Total spend: 3 + 12 = 15; the stale quote adds nothing.
    assert other.json()["cost_cents"] == 1200
    assert abs((carol0 - cash("user:carol")) - 15.0) < 1e-6
    assert count_rows("SELECT units FROM news_mutation_progress WHERE account_id = 'user:carol' AND op_type = 'INSPECT'") == 4
