"""P0 visible-claim billing, display and system-strength boundary.

The visible-claim channel (design 21 section 10, design 22 line 51) is now
priced and displayed as a fixed panel that no custom summary can hide.  These
tests pin the exact billing rule documented in
``ifrontier.services.news_mutation_claims``:

* body text + claim panel share the cumulative per-player, per-file units;
* each changed impact_map entry / direction / scalar self-report is 1 unit;
  free-text claim fields and author-written summaries are visible grapheme
  edits; the auto-derived summary is free;
* the direction atom is waived only when the body-text polarity sign flips
  and both parent and child structured directions agree with the body text;
* player-supplied intensity / market_bias / ttl_seconds stay visible claims
  but never set the robot's system strength, bias or TTL.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from news_mutation_support import (
    cash,
    count_rows,
    create_root_news,
    deliver,
    mutation_env,  # noqa: F401  (pytest fixture)
)
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import news_mutation as mut_db
from ifrontier.services.news_intelligence import (
    NewsIntelligenceEngine,
    build_reader_view,
    visible_text_polarity,
)
from ifrontier.services.news_mutation import NewsMutationService


MEETING = "Weekly meeting."
MEETING_BANG = "Weekly meeting!"
ROOT_TEXT = "本行尚未收到挤兑报告。"
CHILD1_TEXT = "本行已经收到挤兑报告。"
CHILD2_TEXT = "本行已经收到挤兑警报。"


def _commit(env, parent_id: str, new_text: str, claim=None, *, actor: str = "user:alice", key=None, max_spend=None):
    payload = {
        "parent_variant_id": parent_id,
        "editor_id": actor,
        "new_text": new_text,
    }
    if claim is not None:
        payload["visible_claim"] = claim
    if max_spend is not None:
        payload["max_spend_cash"] = max_spend
    return env.client.post(
        "/news/mutations/commit",
        json=payload,
        headers=env.auth(actor, key=key or f"claim-{uuid4()}"),
    )


def _quote(env, parent_id: str, new_text: str, claim=None, *, actor: str = "user:alice"):
    payload = {
        "parent_variant_id": parent_id,
        "editor_id": actor,
        "new_text": new_text,
    }
    if claim is not None:
        payload["visible_claim"] = claim
    return env.client.post(
        "/news/mutations/quote",
        json=payload,
        headers=env.auth(actor, key=f"quote-{uuid4()}"),
    )


def _signals(env, variant_ids, now=None):
    svc = env.service()
    engine = NewsIntelligenceEngine()
    out = []
    for variant_id in variant_ids:
        ctx = svc.get_variant_context(variant_id=variant_id)
        view = build_reader_view(variant_id=variant_id, ctx=ctx)
        out.append((view, engine.build_reader_signal(view, now=now)))
    return out


# ---------------------------------------------------------------------------
# 1. The design-21 section 10 exploit: punctuation edit flips two symbols
# ---------------------------------------------------------------------------


def test_punctuation_only_exploit_pays_claim_inclusive_price(mutation_env):
    env = mutation_env
    svc = env.service()
    up_claim = {
        "impact_map": {"BLUEGOLD": "UP", "FOODMART": "UP"},
        "claim_text": MEETING,
    }
    down_claim = {
        "impact_map": {"BLUEGOLD": "DOWN", "FOODMART": "DOWN"},
        "claim_text": MEETING,
    }
    start = cash("user:alice")

    # Control: the same "." -> "!" body edit with an UNCHANGED claim pays only
    # the single body-text unit (1.00).
    _, control_root = create_root_news(
        svc,
        owner="user:alice",
        text=MEETING,
        symbols=("BLUEGOLD", "FOODMART"),
        deliver_to=["user:alice"],
        visible_claim=up_claim,
    )
    control = _commit(env, control_root, MEETING_BANG, up_claim)
    assert control.status_code == 200, control.text
    control_body = control.json()
    assert control_body["text_edit_units"] == 1
    assert control_body["claim_edit_units"] == 0
    assert control_body["edit_units"] == 1
    assert control_body["cost_cents"] == 100

    card_id, root_id = create_root_news(
        svc,
        owner="user:alice",
        text=MEETING,
        symbols=("BLUEGOLD", "FOODMART"),
        deliver_to=["user:alice"],
        visible_claim=up_claim,
    )
    resp = _commit(env, root_id, MEETING_BANG, down_claim)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    child_id = body["new_variant_id"]

    # 1 body unit + 2 redirected impact_map entries = 3 units; the neutral
    # text polarity explains nothing, so no direction unit is waived.
    assert body["text_edit_units"] == 1
    assert body["claim_edit_units"] == 2
    assert body["claim_waived_units"] == 0
    assert body["claim_charged_units"] == 2
    assert body["edit_units"] == 3
    assert body["cost_cents"] == 700 and body["cost_cash"] == 7.0
    # Materially larger than the 1-unit text-only price (7x at p=1, r=2).
    assert body["cost_cents"] >= 7 * control_body["cost_cents"]
    # Control (1.00) + exploit (7.00) = 8.00 total for Alice.
    assert start - cash("user:alice") == pytest.approx(8.0)
    assert (
        count_rows(
            "SELECT units FROM news_mutation_progress WHERE account_id = ? AND source_id = ? AND op_type = 'MUTATE'",
            ("user:alice", card_id),
        )
        == 3
    )

    # The parent version and its claim remain untouched (append-only).
    assert news_db.get_variant(root_id)["text"] == MEETING
    assert mut_db.get_claim(root_id)["claim"]["impact_map"] == {"BLUEGOLD": "UP", "FOODMART": "UP"}
    assert mut_db.get_claim(child_id)["claim"]["impact_map"] == {"BLUEGOLD": "DOWN", "FOODMART": "DOWN"}

    # Claim units enter the stored version trace metadata.
    meta = mut_db.get_version_meta(child_id)
    assert meta["edit_units"] == 3 and meta["cost_cents"] == 700
    assert meta["diff"]["edit_units"] == 1  # body text diff
    assert meta["diff"]["claim"]["changed"] is True
    assert meta["diff"]["claim"]["units"] == 2
    assert meta["diff"]["claim"]["charged_units"] == 2
    assert meta["diff"]["claim"]["parent_claim_digest"] != meta["diff"]["claim"]["child_claim_digest"]

    detail = env.client.get(
        f"/news/mutations/versions/{child_id}?player_id=user:alice", headers=env.auth("user:alice")
    ).json()
    assert detail["claim_panel"].startswith("【结构化主张】")
    assert "BLUEGOLD 看跌 (DOWN)" in detail["claim_panel"]
    assert "FOODMART 看跌 (DOWN)" in detail["claim_panel"]
    assert detail["claim_change"]["hidden"] is False
    assert detail["claim_change"]["changed"] is True
    assert detail["claim_change"]["units"] == 2
    assert detail["claim_change"]["waived_units"] == 0
    assert "BLUEGOLD 看涨 (UP)" in detail["claim_change"]["before_panel"]
    assert "BLUEGOLD 看跌 (DOWN)" in detail["claim_change"]["after_panel"]

    chain = env.client.get(
        f"/news/mutations/versions/{child_id}/chain?player_id=user:alice",
        headers=env.auth("user:alice"),
    ).json()
    trace = chain["patch_trace"][0]
    assert trace["edit_units"] == 3
    assert trace["text_edit_units"] == 1
    assert trace["claim_edit_units"] == 2
    assert trace["claim_charged_units"] == 2
    assert trace["claim_change"]["changed"] is True
    assert "FOODMART 看跌 (DOWN)" in trace["claim_change"]["after_panel"]

    # Robots see the structured panel and follow the structured (not hidden)
    # direction; the attack is no longer a free reversal.
    view, signal = _signals(env, [child_id])[0]
    assert signal.direction_map == {"BLUEGOLD": -1.0, "FOODMART": -1.0}
    assert "【结构化主张】" in view.robot_news_text()
    assert "BLUEGOLD 看跌 (DOWN)" in view.robot_news_text()


# ---------------------------------------------------------------------------
# 2. Claim-only mutation is accepted and priced; truly unchanged is refused
# ---------------------------------------------------------------------------


def test_claim_only_change_is_priced_and_quote_path_matches(mutation_env):
    env = mutation_env
    svc = env.service()
    up_both = {"impact_map": {"BLUEGOLD": "UP", "FOODMART": "UP"}}
    down_both = {"impact_map": {"BLUEGOLD": "DOWN", "FOODMART": "DOWN"}}
    _, root_id = create_root_news(
        svc,
        owner="user:alice",
        text=MEETING,
        symbols=("BLUEGOLD", "FOODMART"),
        deliver_to=["user:alice"],
        visible_claim=up_both,
    )
    start = cash("user:alice")

    # Same text + same claim (even with different impact_map key order) is not
    # a visible change; both quote and commit refuse it before charging.
    reordered = {"impact_map": {"FOODMART": "UP", "BLUEGOLD": "UP"}}
    for path in ("/news/mutations/quote", "/news/mutations/commit"):
        resp = env.client.post(
            path,
            json={
                "parent_variant_id": root_id,
                "editor_id": "user:alice",
                "new_text": MEETING,
                "visible_claim": reordered,
            },
            headers=env.auth("user:alice", key=f"noop-{uuid4()}"),
        )
        assert resp.status_code == 400, (path, resp.text)
        assert "no visible change" in resp.json()["detail"]
    assert cash("user:alice") == start
    assert count_rows("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == 1

    # Quote for a claim-only change: unchanged body text, 2 redirected symbols.
    quote_resp = _quote(env, root_id, MEETING, down_both)
    assert quote_resp.status_code == 200, quote_resp.text
    quote = quote_resp.json()
    assert quote["text_edit_units"] == 0
    assert quote["claim_edit_units"] == 2
    assert quote["claim_waived_units"] == 0
    assert quote["edit_units"] == 2
    assert quote["cost_cents"] == 300
    assert quote["claim_change"]["changed"] is True
    assert "BLUEGOLD 看跌 (DOWN)" in quote["claim_change"]["after_panel"]

    # The quote binds the full claim digest: committing a different (still
    # visible) claim under the same quote is a mismatch and changes nothing.
    mismatch = env.client.post(
        "/news/mutations/commit",
        json={
            "quote_id": quote["quote_id"],
            "editor_id": "user:alice",
            "new_text": MEETING,
            "visible_claim": {"impact_map": {"BLUEGOLD": "DOWN", "FOODMART": "UP"}},
        },
        headers=env.auth("user:alice", key=f"claim-mismatch-{uuid4()}"),
    )
    assert mismatch.status_code == 409, mismatch.text
    assert "re-quote" in mismatch.json()["detail"]
    assert cash("user:alice") == start
    assert count_rows("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == 1

    committed = env.client.post(
        "/news/mutations/commit",
        json={
            "quote_id": quote["quote_id"],
            "editor_id": "user:alice",
            "new_text": MEETING,
            "visible_claim": down_both,
        },
        headers=env.auth("user:alice", key=f"claim-only-{uuid4()}"),
    )
    assert committed.status_code == 200, committed.text
    body = committed.json()
    assert body["text_edit_units"] == 0
    assert body["claim_edit_units"] == 2
    assert body["edit_units"] == 2
    assert body["cost_cents"] == 300
    child_id = body["new_variant_id"]
    assert news_db.get_variant(child_id)["text"] == MEETING  # body unchanged
    assert mut_db.get_claim(child_id)["claim"]["impact_map"] == {"BLUEGOLD": "DOWN", "FOODMART": "DOWN"}
    assert start - cash("user:alice") == pytest.approx(3.0)
    meta = mut_db.get_version_meta(child_id)
    assert meta["diff"]["edit_units"] == 0
    assert meta["diff"]["claim"]["units"] == 2 and meta["edit_units"] == 2

    # The child's claim is now the parent claim for the next edit; sending the
    # same text/claim again is still a no-visible-change refusal.
    again = _quote(env, child_id, MEETING, down_both)
    assert again.status_code == 400 and "no visible change" in again.json()["detail"]

    # Dropping the claim entirely is a visible (and charged) claim change: the
    # two impact_map entries are removed.
    dropped = _commit(env, child_id, MEETING_BANG)
    assert dropped.status_code == 200, dropped.text
    dropped_body = dropped.json()
    assert dropped_body["visible_claim"] is None
    assert dropped_body["text_edit_units"] == 1
    assert dropped_body["claim_edit_units"] == 2
    assert dropped_body["edit_units"] == 3
    # Cumulative units 2 -> 5: F(5) - F(2) = 31 - 3 = 28.00.
    assert dropped_body["cost_cents"] == 2800


# ---------------------------------------------------------------------------
# 3. Same-direction text + claim change is not double charged
# ---------------------------------------------------------------------------


def test_claim_and_text_same_direction_is_not_double_charged(mutation_env):
    env = mutation_env
    svc = env.service()
    # Parent body "尚未..." is positive and its claim is UP (consistent).
    _, root_id = create_root_news(
        svc,
        owner="user:alice",
        text=ROOT_TEXT,
        deliver_to=["user:alice"],
        visible_claim={"impact_map": {"BLUEGOLD": "UP"}},
    )
    assert visible_text_polarity(ROOT_TEXT) > 0
    assert visible_text_polarity(CHILD1_TEXT) < 0
    resp = _commit(env, root_id, CHILD1_TEXT, {"impact_map": {"BLUEGOLD": "DOWN"}})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # 2 body units (尚未 -> 已经) + 1 direction atom; the direction atom is
    # explained by the visible text edit, so it is waived -> 2 units total.
    assert body["text_edit_units"] == 2
    assert body["claim_edit_units"] == 1
    assert body["claim_waived_units"] == 1
    assert body["claim_charged_units"] == 0
    assert body["edit_units"] == 2
    assert body["cost_cents"] == 300  # same as a text-only 2-unit edit
    assert (
        count_rows(
            "SELECT units FROM news_mutation_progress WHERE account_id = ? AND source_id = ? AND op_type = 'MUTATE'",
            ("user:alice", body["source_id"]),
        )
        == 2
    )
    # The direction change is still auditable in the trace even though waived.
    assert body["claim_change"]["changed"] is True
    assert body["claim_change"]["units"] == 1
    assert body["claim_change"]["waived_units"] == 1
    assert body["claim_change"]["charged_units"] == 0
    assert body["claim_change"]["direction_changes"] == [
        {"symbol": "BLUEGOLD", "before": "UP", "after": "DOWN"}
    ]

    # Two symbols redirected consistently with the same body flip: both
    # direction units are waived, still only the 2 body units are charged.
    _, root2 = create_root_news(
        svc,
        owner="user:alice",
        text=ROOT_TEXT,
        symbols=("BLUEGOLD", "FOODMART"),
        deliver_to=["user:alice"],
        visible_claim={"impact_map": {"BLUEGOLD": "UP", "FOODMART": "UP"}},
    )
    resp2 = _commit(
        env,
        root2,
        CHILD1_TEXT,
        {"impact_map": {"BLUEGOLD": "DOWN", "FOODMART": "DOWN"}},
    )
    assert resp2.status_code == 200, resp2.text
    body2 = resp2.json()
    assert body2["text_edit_units"] == 2
    assert body2["claim_edit_units"] == 2
    assert body2["claim_waived_units"] == 2
    assert body2["claim_charged_units"] == 0
    assert body2["edit_units"] == 2
    assert body2["cost_cents"] == 300

    # Control: the same body edit with no structured claim also costs 3.00.
    _, plain_root = create_root_news(svc, owner="user:alice", text=ROOT_TEXT, deliver_to=["user:alice"])
    plain = _commit(env, plain_root, CHILD1_TEXT)
    assert plain.status_code == 200
    assert plain.json()["edit_units"] == 2 and plain.json()["cost_cents"] == 300
    assert plain.json()["claim_edit_units"] == 0

    # The top-level direction field gets the same treatment: a consistent
    # direction flip is waived; the text-only price is charged.
    _, dir_root = create_root_news(
        svc,
        owner="user:alice",
        text=ROOT_TEXT,
        deliver_to=["user:alice"],
        visible_claim={"direction": "UP"},
    )
    dir_resp = _commit(env, dir_root, CHILD1_TEXT, {"direction": "DOWN"})
    assert dir_resp.status_code == 200, dir_resp.text
    dir_body = dir_resp.json()
    assert dir_body["text_edit_units"] == 2
    assert dir_body["claim_edit_units"] == 1
    assert dir_body["claim_waived_units"] == 1
    assert dir_body["claim_charged_units"] == 0
    assert dir_body["edit_units"] == 2 and dir_body["cost_cents"] == 300
    assert dir_body["claim_change"]["direction_changes"] == [
        {"symbol": None, "before": "UP", "after": "DOWN"}
    ]


def test_waiver_requires_parent_and_child_consistency_with_text(mutation_env):
    env = mutation_env
    svc = env.service()
    # Parent body is positive but the parent claim says DOWN (inconsistent);
    # the child body is negative but the child claim says UP (inconsistent).
    # The direction flip is NOT explained by the parent/child visible text
    # claim consistency, so it is charged in full.
    _, root_id = create_root_news(
        svc,
        owner="user:alice",
        text=ROOT_TEXT,
        deliver_to=["user:alice"],
        visible_claim={"impact_map": {"BLUEGOLD": "DOWN"}},
    )
    resp = _commit(env, root_id, CHILD1_TEXT, {"impact_map": {"BLUEGOLD": "UP"}})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["text_edit_units"] == 2
    assert body["claim_edit_units"] == 1
    assert body["claim_waived_units"] == 0
    assert body["claim_charged_units"] == 1
    assert body["edit_units"] == 3
    assert body["cost_cents"] == 700


# ---------------------------------------------------------------------------
# 4. A custom summary can neither hide nor override the structured claim
# ---------------------------------------------------------------------------


def test_contradictory_and_hiding_summaries_cannot_override_structured_claim():
    engine = NewsIntelligenceEngine()
    # Summary says "bullish" while the structured panel says DOWN.  Readers
    # see both; robots follow the structured field and register visible conflict.
    view = build_reader_view(
        variant_id="v-conflict",
        ctx={
            "text": MEETING,
            "author_id": "user:alice",
            "kind": "RUMOR",
            "symbols": ["BLUEGOLD"],
            "source_id": "card-conflict",
            "visible_claim": {
                "impact_map": {"BLUEGOLD": "DOWN"},
                "claim_text": "作者主张：BLUEGOLD 看涨，强烈推荐买入",
            },
        },
    )
    signal = engine.build_reader_signal(view)
    assert signal.direction_map == {"BLUEGOLD": -1.0}
    assert signal.claim_text_conflict is True
    robot_text = view.robot_news_text()
    assert "作者主张：BLUEGOLD 看涨，强烈推荐买入" in robot_text
    assert "【结构化主张】" in robot_text
    assert "BLUEGOLD 看跌 (DOWN)" in robot_text
    assert signal.visible_claim_panel == view.claim_panel

    # The old hiding bug: a custom summary equal to the body text used to make
    # robot_news_text return the body only, hiding the structured recommendation.
    hiding = build_reader_view(
        variant_id="v-hiding",
        ctx={
            "text": MEETING,
            "author_id": "user:alice",
            "kind": "RUMOR",
            "symbols": ["BLUEGOLD"],
            "source_id": "card-hiding",
            "visible_claim": {
                "impact_map": {"BLUEGOLD": "DOWN"},
                "claim_text": MEETING,
            },
        },
    )
    hiding_text = hiding.robot_news_text()
    assert hiding_text.startswith(MEETING)
    assert "【结构化主张】" in hiding_text and "BLUEGOLD 看跌 (DOWN)" in hiding_text
    assert engine.build_reader_signal(hiding).direction_map == {"BLUEGOLD": -1.0}
    assert engine.build_reader_signal(hiding).claim_text_conflict is False

    # The auto-derived summary is a restatement, not an independent opinion:
    # it never creates a conflict or a second direction source.
    auto = build_reader_view(
        variant_id="v-auto",
        ctx={
            "text": MEETING,
            "author_id": "user:alice",
            "kind": "RUMOR",
            "symbols": ["BLUEGOLD"],
            "source_id": "card-auto",
            "visible_claim": {"impact_map": {"BLUEGOLD": "DOWN"}},
        },
    )
    auto_signal = engine.build_reader_signal(auto)
    assert auto_signal.claim_text_conflict is False
    assert auto_signal.direction_map == {"BLUEGOLD": -1.0}
    assert "作者主张：BLUEGOLD 看跌" in auto.robot_news_text()
    assert auto.claim_panel == "【结构化主张】\n标的：BLUEGOLD 看跌 (DOWN)"


# ---------------------------------------------------------------------------
# 5. Player intensity / market_bias / ttl_seconds are visible claims only
# ---------------------------------------------------------------------------


def test_player_strength_claims_cannot_set_system_strength_or_ttl(mutation_env):
    env = mutation_env
    svc = env.service()
    loud = {
        "impact_map": {"BLUEGOLD": "DOWN"},
        "claim_text": "weekly meeting",
        "intensity": 1.0,
        "market_bias": 0.9,
        "ttl_seconds": 7 * 24 * 3600,
        "confidence": 1.0,
    }
    quiet = {
        "impact_map": {"BLUEGOLD": "DOWN"},
        "claim_text": "weekly meeting",
        "intensity": 0.0,
        "market_bias": -1.0,
        "ttl_seconds": 30,
        "confidence": 0.0,
    }
    _, root_a = create_root_news(
        svc, owner="user:alice", text="neutral meeting", deliver_to=["user:alice"], visible_claim=loud
    )
    _, root_b = create_root_news(
        svc, owner="user:alice", text="neutral meeting", deliver_to=["user:alice"], visible_claim=quiet
    )
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    (view_a, sig_a), (view_b, sig_b) = _signals(env, [root_a, root_b], now=now)
    engine = NewsIntelligenceEngine()

    # The author self-reports are displayed but never used as system strength,
    # market bias or TTL.
    assert sig_a.intensity == sig_b.intensity == engine._intensity(
        news_kind="RUMOR", force_level="NONE", news_text="neutral meeting"
    )
    assert sig_a.intensity not in (0.0, 1.0)
    assert sig_a.market_bias == sig_b.market_bias == 0.0
    assert sig_a.ttl_seconds == sig_b.ttl_seconds == engine._ttl_by_kind("RUMOR") == 1200
    assert sig_a.ttl_seconds != loud["ttl_seconds"] and sig_a.ttl_seconds != quiet["ttl_seconds"]

    # The claims remain visible to readers/robots, clearly labelled as
    # author self-reports that do not decide system strength/time.
    text_a = view_a.robot_news_text()
    assert "强度（作者自述，不决定系统强度）：1.00" in text_a
    assert "市场倾向（作者自述，不决定系统强度）：0.90" in text_a
    assert "时效（作者自述，不决定系统时效）：604800 秒" in text_a
    assert "强度（作者自述，不决定系统强度）：0.00" in view_b.robot_news_text()
    assert sig_a.visible_claim_text == "weekly meeting"
    assert "BLUEGOLD 看跌 (DOWN)" in sig_a.visible_claim_panel

    # The derived reader outlook is identical for the identical visible
    # direction: a claimant cannot buy a larger system reaction by claiming
    # intensity=1.0 / market_bias=0.9 / ttl=7 days.
    engine.ingest(sig_a)
    outlook_a = engine.symbol_outlook(symbol="BLUEGOLD", now=now)
    engine_b = NewsIntelligenceEngine()
    engine_b.ingest(sig_b)
    outlook_b = engine_b.symbol_outlook(symbol="BLUEGOLD", now=now)
    assert outlook_a == outlook_b
    assert outlook_a.net_bias == pytest.approx(outlook_b.net_bias)
    assert outlook_a.urgency == pytest.approx(outlook_b.urgency)

    # System kinds derive market bias / TTL / intensity from the system kind
    # and force level; a claim's ttl=30 or market_bias=0.99 cannot override.
    system_ctx = {
        "text": "neutral meeting",
        "author_id": "system",
        "kind": "WORLD_EVENT",
        "symbols": ["BLUEGOLD"],
        "source_id": "sys-card",
        "visible_claim": {
            "impact_map": {"BLUEGOLD": "DOWN"},
            "intensity": 0.0,
            "market_bias": 0.99,
            "ttl_seconds": 30,
        },
    }
    system_sig = engine.build_reader_signal(build_reader_view(variant_id="sys-v", ctx=system_ctx))
    assert system_sig.ttl_seconds == engine._ttl_by_kind("WORLD_EVENT") == 4 * 3600
    assert system_sig.market_bias == pytest.approx(-0.2)
    assert system_sig.intensity == pytest.approx(
        engine._intensity(news_kind="WORLD_EVENT", force_level="NONE", news_text="neutral meeting")
    )
    assert system_sig.intensity != 0.0 and system_sig.ttl_seconds != 30


# ---------------------------------------------------------------------------
# 6. Structured claims are visible to robots, inbox and version detail
# ---------------------------------------------------------------------------


def test_structured_claim_visible_in_robots_inbox_version_detail_and_chain(mutation_env):
    env = mutation_env
    svc = env.service()
    root_claim = {
        "impact_map": {"BLUEGOLD": "UP"},
        "subject": "port:harbor-7",
        "claim_text": MEETING,
    }
    child_claim = {
        "impact_map": {"BLUEGOLD": "DOWN", "FOODMART": "UP"},
        "subject": "port:harbor-7",
        "claim_text": MEETING,
    }
    card_id, root_id = create_root_news(
        svc,
        owner="user:alice",
        text=MEETING,
        symbols=("BLUEGOLD", "FOODMART"),
        deliver_to=["user:alice"],
        visible_claim=root_claim,
    )
    resp = _commit(env, root_id, MEETING_BANG, child_claim)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    child_id = body["new_variant_id"]
    assert body["text_edit_units"] == 1
    assert body["claim_edit_units"] == 2  # BLUEGOLD redirect + FOODMART entry add
    assert body["claim_waived_units"] == 0
    assert body["edit_units"] == 3
    assert body["claim_panel"] == (
        "【结构化主张】\n"
        "标的：BLUEGOLD 看跌 (DOWN)；FOODMART 看涨 (UP)\n"
        "主体：port:harbor-7"
    )
    assert body["visible_claim"]["impact_map"] == {"BLUEGOLD": "DOWN", "FOODMART": "UP"}

    # Version detail shows the structured panel separately from the custom
    # summary, plus the readable-layer claim change.
    detail = env.client.get(
        f"/news/mutations/versions/{child_id}?player_id=user:alice", headers=env.auth("user:alice")
    ).json()
    assert detail["visible_claim"]["impact_map"] == {"BLUEGOLD": "DOWN", "FOODMART": "UP"}
    assert detail["claim_text"] == MEETING
    assert detail["claim_panel"] == body["claim_panel"]
    assert detail["claim_change"]["hidden"] is False
    assert "BLUEGOLD 看涨 (UP)" in detail["claim_change"]["before_panel"]
    assert "FOODMART 看涨 (UP)" in detail["claim_change"]["after_panel"]
    assert detail["claim_change"]["direction_changes"] == [
        {"symbol": "BLUEGOLD", "before": "UP", "after": "DOWN"}
    ]

    chain = env.client.get(
        f"/news/mutations/versions/{child_id}/chain?player_id=user:alice",
        headers=env.auth("user:alice"),
    ).json()
    assert chain["current"]["claim_panel"] == body["claim_panel"]
    assert chain["ancestors"][0]["claim_panel"].startswith("【结构化主张】")
    trace = chain["patch_trace"][0]
    assert trace["claim_change"]["atoms"][0]["field"] == "impact_map"
    assert trace["claim_change"]["atoms"][0]["symbol"] == "BLUEGOLD"
    assert trace["claim_edit_units"] == 2

    # Inbox projection (service layer used by /news/inbox) carries the
    # structured claim and the fixed panel; a custom summary cannot replace it.
    deliver(svc, child_id, "user:bob", sender="user:alice")
    inbox = svc.list_inbox(player_id="user:bob", limit=20)
    child_item = next(item for item in inbox if item["variant_id"] == child_id)
    assert child_item["visible_claim"]["impact_map"] == {"BLUEGOLD": "DOWN", "FOODMART": "UP"}
    assert child_item["claim_text"] == MEETING
    assert child_item["claim_panel"] == body["claim_panel"]
    assert child_item["is_rewritten"] is True and child_item["rewrite_layers"] == 1
    assert "FOODMART 看涨 (UP)" in child_item["claim_panel"]

    # Robots consume the same structured view: body text + summary + panel.
    ctx = svc.get_variant_context(variant_id=child_id)
    assert ctx["claim_panel"] == body["claim_panel"]
    view, signal = _signals(env, [child_id])[0]
    robot_text = view.robot_news_text()
    assert MEETING in robot_text and MEETING_BANG in robot_text
    assert "【结构化主张】" in robot_text
    assert "BLUEGOLD 看跌 (DOWN)" in robot_text and "FOODMART 看涨 (UP)" in robot_text
    assert signal.direction_map == {"BLUEGOLD": -1.0, "FOODMART": 1.0}
    assert signal.visible_claim_text == MEETING
    assert signal.visible_claim_panel == body["claim_panel"]


# ---------------------------------------------------------------------------
# 7. Claim trace follows can_read_variant: hidden ancestors never leak
# ---------------------------------------------------------------------------


def test_claim_trace_respects_hidden_ancestor_permissions(mutation_env):
    env = mutation_env
    svc = env.service()
    ms = NewsMutationService(svc)
    _, root_id = create_root_news(
        svc,
        owner="user:alice",
        text=ROOT_TEXT,
        deliver_to=["user:alice"],
        visible_claim={"impact_map": {"BLUEGOLD": "UP"}, "subject": "ALPHA"},
    )
    child1 = ms.commit_mutation(
        parent_variant_id=root_id,
        editor_id="user:alice",
        new_text=CHILD1_TEXT,
        visible_claim={"impact_map": {"BLUEGOLD": "DOWN"}, "subject": "BETA"},
    )
    assert child1.claim_waived_units == 1  # consistent body flip waived
    deliver(svc, child1.new_variant_id, "user:bob", sender="user:alice")
    child2 = ms.commit_mutation(
        parent_variant_id=child1.new_variant_id,
        editor_id="user:bob",
        new_text=CHILD2_TEXT,
        visible_claim={"impact_map": {"BLUEGOLD": "DOWN"}, "subject": "GAMMA"},
    )
    deliver(svc, child2.new_variant_id, "user:carol", sender="user:bob")

    # Carol holds only the final version: her own claim (GAMMA) is visible,
    # but both hidden ancestors' claims (ALPHA/BETA) and change metadata are not.
    carol_blob = json.dumps(
        [
            env.client.get(
                f"/news/mutations/versions/{child2.new_variant_id}?player_id=user:carol",
                headers=env.auth("user:carol"),
            ).json(),
            env.client.get(
                f"/news/mutations/versions/{child2.new_variant_id}/chain?player_id=user:carol",
                headers=env.auth("user:carol"),
            ).json(),
        ],
        ensure_ascii=False,
    )
    assert "GAMMA" in carol_blob
    for hidden in ("ALPHA", "BETA", "user:alice"):
        assert hidden not in carol_blob, hidden
    carol_detail = json.loads(carol_blob)[0]
    assert carol_detail["claim_change"] == {"hidden": True}
    carol_chain = json.loads(carol_blob)[1]
    assert [p["hidden"] for p in carol_chain["patch_trace"]] == [True, True]
    assert all(p["claim_change"] == {"hidden": True} for p in carol_chain["patch_trace"])
    assert all("claim_change" not in a and "claim_panel" not in a for a in carol_chain["ancestors"])

    # Carol's paid inspection of layer 1 must not reveal the hidden parent's
    # claim either (the claim layer follows the same permission rule as text).
    carol_quote = env.client.post(
        "/news/patches/quote",
        json={
            "variant_id": child2.new_variant_id,
            "player_id": "user:carol",
            "layer": 1,
            "window_start": 8,
            "window_length": 2,
        },
        headers=env.auth("user:carol"),
    )
    assert carol_quote.status_code == 200, carol_quote.text
    assert carol_quote.json()["claim_change"] == {"hidden": True}
    assert "BETA" not in carol_quote.text
    carol_paid = env.client.post(
        "/news/patches/commit",
        json={
            "variant_id": child2.new_variant_id,
            "player_id": "user:carol",
            "layer": 1,
            "window_start": 8,
            "window_length": 2,
        },
        headers=env.auth("user:carol", key=f"carol-inspect-{uuid4()}"),
    )
    assert carol_paid.status_code == 200, carol_paid.text
    assert carol_paid.json()["claim_change"] == {"hidden": True}
    assert "BETA" not in carol_paid.text and "ALPHA" not in carol_paid.text

    # Bob authored child2 and received child1: the child1 -> child2 layer is
    # free/readable, so he sees BETA -> GAMMA claim metadata.  The root -> child1
    # layer stays hidden (root unreadable), and ALPHA never appears.
    bob_chain_resp = env.client.get(
        f"/news/mutations/versions/{child2.new_variant_id}/chain?player_id=user:bob",
        headers=env.auth("user:bob"),
    )
    assert bob_chain_resp.status_code == 200, bob_chain_resp.text
    bob_chain = bob_chain_resp.json()
    assert [a["hidden"] for a in bob_chain["ancestors"]] == [True, False]
    assert bob_chain["patch_trace"][0]["hidden"] is False
    assert bob_chain["patch_trace"][0]["claim_change"]["hidden"] is False
    assert "BETA" in bob_chain["patch_trace"][0]["claim_change"]["before_panel"]
    assert "GAMMA" in bob_chain["patch_trace"][0]["claim_change"]["after_panel"]
    assert bob_chain["patch_trace"][1]["hidden"] is True
    assert bob_chain["patch_trace"][1]["claim_change"] == {"hidden": True}
    assert "ALPHA" not in bob_chain_resp.text

    bob_quote = env.client.post(
        "/news/patches/quote",
        json={
            "variant_id": child2.new_variant_id,
            "player_id": "user:bob",
            "layer": 1,
            "window_start": 8,
            "window_length": 2,
        },
        headers=env.auth("user:bob"),
    )
    assert bob_quote.status_code == 200, bob_quote.text
    assert bob_quote.json()["free"] is True
    bob_claim_change = bob_quote.json()["claim_change"]
    assert bob_claim_change["hidden"] is False
    assert "BETA" in bob_claim_change["before_panel"]
    assert "GAMMA" in bob_claim_change["after_panel"]
    assert bob_claim_change["units"] == 4  # subject "BETA" -> "GAMMA"
    assert "ALPHA" not in bob_quote.text
