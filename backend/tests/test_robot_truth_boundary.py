"""P2 robot truth boundary: readers/robots only use visible text, claims, versions and sources.

The tests capture the *actual* arguments passed to
``run_commonbot_for_earnings`` by ``CommonBotEmergencyRunner`` (no online model
is used) and compare reader-visible inputs, engine signals and deterministic
decisions.  Hidden card ``truth_payload``, writer ``risk_roll``, future plot
facts and private ancestors must never steer a bot's direction; same-source
repetition folds into one evidence cluster, while independent receipts add up.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from uuid import uuid4

import pytest

from news_mutation_support import (
    cash,
    count_rows,
    create_root_news,
    deliver,
    mutation_env,  # noqa: F401  (pytest fixture)
)
from ifrontier.domain.events.envelope import EventEnvelopeJson
from ifrontier.domain.events.types import EventType
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import create_account
from ifrontier.services import commonbot_emergency as emergency_module
from ifrontier.services.commonbot_emergency import CommonBotCohortConfig, CommonBotEmergencyRunner
from ifrontier.services.news import NewsService
from ifrontier.services.news_evidence_primitives import EvidenceError
from ifrontier.services.news_evidence_sources import resolve_news_variant
from ifrontier.services.news_intelligence import (
    NewsIntelligenceEngine,
    build_reader_view,
    visible_text_polarity,
)


SECRET_A = "HIDDEN-TRUTH-A-7ad1"
SECRET_B = "HIDDEN-TRUTH-B-9c2e"
BOT_ACCOUNT = "bot:probe"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _prep_bot() -> None:
    create_account(BOT_ACCOUNT, owner_type="bot", initial_cash=5_000_000.0)
    news_db.create_user(BOT_ACCOUNT)


def _cohort(*, is_insider: bool = False, use_llm: bool = False) -> List[CommonBotCohortConfig]:
    return [
        CommonBotCohortConfig(
            cohort_id="probe",
            bot_id="commonbot:probe",
            account_id=BOT_ACCOUNT,
            use_llm=use_llm,
            is_insider=is_insider,
            rumor_sensitivity=1.0,
            risk_appetite=1.0,
            llm_preference=0.0,
        )
    ]


def _runner(env, *, is_insider: bool = False) -> CommonBotEmergencyRunner:
    runner = CommonBotEmergencyRunner(
        news=env.service(),
        event_store=SqliteEventStore(),
        cohorts=_cohort(is_insider=is_insider),
    )
    # Decisions are what this suite inspects; never touch the matching engine.
    runner._submit_trade_from_intent = lambda **kwargs: None  # type: ignore[method-assign]
    return runner


def _broadcast_event(variant_id: str, *, channel: str = "GLOBAL_MANDATORY") -> EventEnvelopeJson:
    return EventEnvelopeJson(
        event_id=uuid4(),
        event_type=str(EventType.NEWS_BROADCASTED),
        occurred_at=datetime.now(timezone.utc),
        correlation_id=uuid4(),
        causation_id=None,
        actor={"agent_id": "robot-test"},
        payload={"channel": channel, "variant_id": variant_id},
    )


def _capture_bot_inputs(monkeypatch) -> List[Dict[str, Any]]:
    calls: List[Dict[str, Any]] = []

    def _stub(**kwargs):
        calls.append(dict(kwargs))
        decision = EventEnvelopeJson(
            event_id=uuid4(),
            event_type=str(EventType.AI_COMMONBOT_DECISION),
            occurred_at=datetime.now(timezone.utc),
            correlation_id=kwargs.get("correlation_id"),
            causation_id=None,
            actor={"agent_id": kwargs.get("bot_id")},
            payload={
                "bot_id": kwargs.get("bot_id"),
                "symbol": kwargs.get("symbol"),
                "action": "HOLD",
            },
        )
        return decision, None

    monkeypatch.setattr(emergency_module, "run_commonbot_for_earnings", _stub)
    return calls


def _actions(emitted: List[EventEnvelopeJson]) -> List[str]:
    out: List[str] = []
    for event in emitted:
        et = str(getattr(event.event_type, "value", event.event_type))
        if "AI_COMMONBOT_DECISION" in et:
            out.append(str((event.payload or {}).get("action") or ""))
    return out


def _card_with_root(
    svc: NewsService,
    *,
    owner: str,
    text: str,
    truth_payload: Dict[str, Any],
    kind: str = "RUMOR",
    tags: tuple = (),
    risk_roll: Optional[Dict[str, Any]] = None,
    visible_claim: Optional[Dict[str, Any]] = None,
) -> tuple[str, str]:
    card_id, _ = svc.create_card(
        kind=kind,
        image_anchor_id=None,
        image_uri=None,
        truth_payload=dict(truth_payload),
        symbols=["BLUEGOLD"],
        tags=list(tags),
        actor_id=owner,
    )
    variant_id, _ = svc.emit_variant(
        card_id=card_id,
        author_id=owner,
        text=text,
        risk_roll=risk_roll,
        visible_claim=visible_claim,
    )
    return card_id, variant_id


def _visible_part(call: Dict[str, Any]) -> Dict[str, Any]:
    """The reader-visible portion of a captured common-bot call."""
    return {
        "bot_id": call.get("bot_id"),
        "symbol": call.get("symbol"),
        "news_text": call.get("news_text"),
        "author_id": call.get("author_id"),
        "mutation_depth": call.get("mutation_depth"),
        "truth_payload": call.get("truth_payload"),
        "strategy_signal": call.get("strategy_signal"),
        "is_insider": call.get("is_insider"),
    }


# ---------------------------------------------------------------------------
# Pure reader view / polarity / claim and engine clustering
# ---------------------------------------------------------------------------


def test_reader_view_structurally_drops_hidden_truth_risk_and_future_fields():
    ctx = {
        "variant_id": "v1",
        "text": "本行尚未收到挤兑报告。",
        "author_id": "user:alice",
        "mutation_depth": 1,
        "symbols": ["BLUEGOLD", "BLUEGold", "CIVILBANK"],
        "kind": "RUMOR",
        "source_id": "card-1",
        "visible_claim": {"impact_map": {"BLUEGOLD": "DOWN"}, "claim_text": "作者主张：BLUEGOLD 看跌"},
        # Everything below is hidden/unauthorised material that the real
        # get_variant_context no longer returns; the reader view must ignore it
        # even if a buggy caller leaks it into the context mapping.
        "truth_payload": {"direction": "UP", "impact_map": {"BLUEGOLD": "UP"}, "secret": SECRET_A},
        "truth_payload_json": json.dumps({"direction": "UP", "secret": SECRET_A}),
        "risk_roll": {"direction": "DOWN", "secret": SECRET_B},
        "future_plot": {"outcome": "DOWN", "secret": SECRET_A},
        "hidden_author": "user:mallory",
    }
    view = build_reader_view(variant_id="v1", ctx=ctx)
    blob = json.dumps(
        {
            "text": view.text,
            "author_id": view.author_id,
            "kind": view.kind,
            "symbols": view.symbols,
            "claim": view.visible_claim,
            "claim_text": view.claim_text,
            "source_group": view.source_group,
        },
        ensure_ascii=False,
    )
    for forbidden in (SECRET_A, SECRET_B, "truth_payload", "risk_roll", "future_plot", "hidden_author"):
        assert forbidden not in blob
    assert view.source_group == "card-1"
    assert view.symbols == ("BLUEGOLD", "CIVILBANK")  # normalised + deduplicated
    assert view.mutation_depth == 1
    assert "作者主张" in view.robot_news_text()
    # No claim -> robot text is exactly the visible text.
    plain = build_reader_view(variant_id="v2", ctx={"text": "abc", "symbols": ["X"], "kind": "RUMOR", "source_id": "c2"})
    assert plain.robot_news_text() == "abc" and plain.visible_claim is None


def test_visible_polarity_handles_negation_and_claims_without_truth():
    assert visible_text_polarity("主干未断") > 0
    assert visible_text_polarity("主干已断") < 0
    assert visible_text_polarity("本行尚未收到挤兑报告。") > 0
    assert visible_text_polarity("本行已经收到挤兑报告。") < 0
    assert visible_text_polarity("条条大路通罗马") == 0.0

    engine = NewsIntelligenceEngine()
    # Same hidden-truth payload for both; only visible text differs.
    hidden = {"direction": "UP", "impact_map": {"BLUEGOLD": "UP"}, "secret": SECRET_A}
    original = build_reader_view(
        variant_id="v-orig",
        ctx={"text": "主干未断", "author_id": "user:alice", "kind": "RUMOR", "symbols": ["BLUEGOLD"], "source_id": "card-1", "truth_payload": hidden},
    )
    reverse = build_reader_view(
        variant_id="v-rev",
        ctx={"text": "主干已断", "author_id": "user:alice", "kind": "RUMOR", "symbols": ["BLUEGOLD"], "source_id": "card-1", "truth_payload": hidden},
    )
    sig_orig = engine.build_reader_signal(original)
    sig_rev = engine.build_reader_signal(reverse)
    assert sig_orig.direction_map == {"BLUEGOLD": 1.0}
    assert sig_rev.direction_map == {"BLUEGOLD": -1.0}
    # Hidden truth never appears in a signal; the source card groups them.
    for signal in (sig_orig, sig_rev):
        assert signal.source_group == "card-1"
        assert SECRET_A not in json.dumps(signal.__dict__, ensure_ascii=False, default=str)
        assert "truth_payload" not in json.dumps(signal.__dict__, ensure_ascii=False, default=str)

    # An explicit public claim sets direction; contradictory visible text is
    # flagged as a readable conflict (weaker weight), not silently trusted truth.
    claim_view = build_reader_view(
        variant_id="v-claim",
        ctx={
            "text": "主干未断",
            "author_id": "user:alice",
            "kind": "RUMOR",
            "symbols": ["BLUEGOLD"],
            "source_id": "card-1",
            "visible_claim": {"impact_map": {"BLUEGOLD": "DOWN"}, "claim_text": "作者主张：两条主干已断"},
        },
    )
    claim_signal = engine.build_reader_signal(claim_view)
    assert claim_signal.direction_map == {"BLUEGOLD": -1.0}
    assert claim_signal.claim_text_conflict is True
    assert "作者主张" in claim_signal.visible_claim_text


def test_same_source_clusters_fold_and_independent_sources_add_up():
    engine = NewsIntelligenceEngine()

    def view(variant_id: str, source: str, text: str = "主干已断", author: str = "user:alice"):
        return build_reader_view(
            variant_id=variant_id,
            ctx={
                "text": text,
                "author_id": author,
                "kind": "RUMOR",
                "symbols": ["BLUEGOLD"],
                "source_id": source,
            },
        )

    # Ten forwards / retellings of one source: one cluster, one independent
    # source, bounded attention bump; never ten witnesses.
    ten = NewsIntelligenceEngine()
    for index in range(10):
        ten.ingest(ten.build_reader_signal(view(f"fwd-{index}", "card-A")))
    ten_outlook = ten.symbol_outlook(symbol="BLUEGOLD")
    assert len({signal.cluster_id for signal in ten._signals}) == 1
    assert ten_outlook.independent_sources == 1
    assert ten_outlook.corroboration == pytest.approx(1.0 / 3.0)
    assert ten_outlook.net_bias < -0.2

    # Two independent receipts (different card sources): two clusters, two
    # independent sources, stronger combined signal and higher corroboration.
    two = NewsIntelligenceEngine()
    two.ingest(two.build_reader_signal(view("receipt-1", "card-A")))
    two.ingest(two.build_reader_signal(view("receipt-2", "card-B")))
    two_outlook = two.symbol_outlook(symbol="BLUEGOLD")
    assert len({signal.cluster_id for signal in two._signals}) == 2
    assert two_outlook.independent_sources == 2
    assert two_outlook.corroboration == pytest.approx(2.0 / 3.0)
    assert abs(two_outlook.net_bias) > abs(ten_outlook.net_bias)

    # Same source publishing opposite claims: one source contradicting itself
    # -> net near zero, high conflict, not two independent witnesses.
    split = NewsIntelligenceEngine()
    split.ingest(split.build_reader_signal(view("v-orig", "card-A", text="主干未断")))
    split.ingest(split.build_reader_signal(view("v-rev", "card-A", text="主干已断")))
    split_outlook = split.symbol_outlook(symbol="BLUEGOLD")
    assert len({signal.cluster_id for signal in split._signals}) == 1
    # A source contradicting itself ends with a near-zero cluster and provides
    # no independent corroboration; it is not counted as a witness.
    assert split_outlook.independent_sources == 0
    assert split_outlook.conflict > 0.8
    assert abs(split_outlook.net_bias) < 0.1


# ---------------------------------------------------------------------------
# Robot input capture: same visible input / different hidden truth
# ---------------------------------------------------------------------------


def test_same_visible_text_with_different_hidden_truth_yields_identical_robot_input(mutation_env, monkeypatch):
    env = mutation_env
    _prep_bot()
    svc = env.service()
    visible_text = "本行已经收到挤兑报告。"
    # Card A and card B are independent issues with identical visible metadata
    # but opposite hidden truth; card B also carries hidden risk_roll.
    card_a, root_a = _card_with_root(
        svc, owner="user:alice", text=visible_text,
        truth_payload={"kind": "RUMOR", "direction": "UP", "secret_truth": SECRET_A},
    )
    card_b, root_b = _card_with_root(
        svc, owner="user:alice", text=visible_text,
        truth_payload={"kind": "RUMOR", "direction": "DOWN", "secret_truth": SECRET_B},
        risk_roll={"direction": "UP", "impact_map": {"BLUEGOLD": "UP"}, "secret": SECRET_B},
    )
    # Hidden truth really is stored and differs.
    assert news_db.get_main_card(card_a).truth_payload["direction"] == "UP"
    assert news_db.get_main_card(card_b).truth_payload["direction"] == "DOWN"
    assert SECRET_A in json.dumps(news_db.get_main_card(card_a).truth_payload)
    assert SECRET_B in json.dumps(news_db.get_main_card(card_b).truth_payload)

    calls = _capture_bot_inputs(monkeypatch)
    runner_a = _runner(env)
    emitted_a = runner_a.maybe_react(broadcast_event=_broadcast_event(root_a), force=True)
    assert len(calls) == 1
    cap_a = _visible_part(calls[0])
    assert _actions(emitted_a) == ["HOLD"]  # capture stub

    runner_b = _runner(env)
    calls.clear()
    emitted_b = runner_b.maybe_react(broadcast_event=_broadcast_event(root_b), force=True)
    assert len(calls) == 1
    cap_b = _visible_part(calls[0])

    # Reader-visible inputs and the derived strategy signal are identical up to
    # sub-millisecond time-decay drift; the only difference in the hidden world
    # (truth + risk_roll) never reaches them.
    for key in ("bot_id", "symbol", "news_text", "author_id", "mutation_depth", "truth_payload", "is_insider"):
        assert cap_a[key] == cap_b[key], key
    for key, value in cap_a["strategy_signal"].items():
        assert value == pytest.approx(cap_b["strategy_signal"][key], abs=1e-4), key
    assert cap_a["news_text"] == visible_text
    assert cap_a["truth_payload"] == {"kind": "RUMOR"}
    assert cap_a["strategy_signal"]["net_bias"] < 0  # visible text is negative
    for captured in (calls[0],):
        blob = json.dumps(captured, ensure_ascii=False, default=str)
        for forbidden in (SECRET_A, SECRET_B, "truth_payload", "risk_roll", "direction", "impact_map"):
            if forbidden in {"truth_payload", "risk_roll"}:
                # The key may only hold {"kind": ...}; never any hidden payload.
                assert forbidden not in json.dumps(captured.get("truth_payload") or {})
            elif forbidden == "direction":
                assert forbidden not in json.dumps(captured.get("truth_payload") or {})
            else:
                assert SECRET_A not in blob and SECRET_B not in blob
    assert _actions(emitted_b) == ["HOLD"]  # capture stub (real action tested below)

    # The safe context has no hidden truth keys at all.
    for variant_id in (root_a, root_b):
        ctx = svc.get_variant_context(variant_id=variant_id)
        assert ctx is not None
        blob = json.dumps(ctx, ensure_ascii=False)
        for forbidden in (SECRET_A, SECRET_B, "truth_payload", "truth_payload_json", "risk_roll"):
            assert forbidden not in blob
        assert ctx["kind"] == "RUMOR" and ctx["source_id"] in {card_a, card_b}


# ---------------------------------------------------------------------------
# Deterministic decisions: visible text / claim drives direction, not truth
# ---------------------------------------------------------------------------


def test_robot_direction_follows_visible_text_and_claim_not_card_truth(mutation_env):
    env = mutation_env
    _prep_bot()
    svc = env.service()
    card_id, root_id = _card_with_root(
        svc,
        owner="user:alice",
        text="主干未断",
        truth_payload={"kind": "RUMOR", "direction": "UP", "secret_truth": SECRET_A},
    )
    # Same card, same hidden UP truth: reverse the visible claim to "已断".
    reverse_id, _ = svc.mutate_variant(
        parent_variant_id=root_id,
        editor_id="user:alice",
        new_text="主干已断",
        risk_roll={"direction": "UP", "impact_map": {"BLUEGOLD": "UP"}},
    )
    # A neutral headline whose author publishes a visible DOWN claim.
    claim_card, claim_root = _card_with_root(
        svc,
        owner="user:alice",
        text="该公司发布公告。",
        truth_payload={"kind": "RUMOR", "direction": "UP", "secret_truth": SECRET_A},
        visible_claim={"impact_map": {"BLUEGOLD": "DOWN"}, "claim_text": "作者主张：两条主干已断", "ttl_seconds": 900},
    )
    assert news_db.get_main_card(card_id).truth_payload["direction"] == "UP"

    runner = _runner(env)
    original = _actions(runner.maybe_react(broadcast_event=_broadcast_event(root_id), force=True))
    assert original == ["BUY"], original

    # Reverse text on the SAME card with hidden truth still UP -> SELL.  If the
    # robot inherited the card's truth direction it would have stayed BUY.
    reverse_runner = _runner(env)
    reverse = _actions(reverse_runner.maybe_react(broadcast_event=_broadcast_event(reverse_id), force=True))
    assert reverse == ["SELL"], reverse

    # Insiders are not given hidden truth either: same visible input -> SELL.
    insider_runner = _runner(env, is_insider=True)
    insider = _actions(insider_runner.maybe_react(broadcast_event=_broadcast_event(reverse_id), force=True))
    assert insider == ["SELL"], insider

    # Visible claim drives a neutral text: hidden truth says UP, claim says
    # DOWN -> SELL, and the claim text is part of the robot's visible input.
    claim_runner = _runner(env)
    claim_actions = _actions(claim_runner.maybe_react(broadcast_event=_broadcast_event(claim_root), force=True))
    assert claim_actions == ["SELL"], claim_actions
    claim_signal = claim_runner._intel._signals[-1]
    assert claim_signal.direction_map == {"BLUEGOLD": -1.0}
    assert claim_signal.visible_claim_text == "作者主张：两条主干已断"


def test_robot_ignores_risk_roll_and_stays_deterministic(mutation_env, monkeypatch):
    env = mutation_env
    _prep_bot()
    svc = env.service()
    visible_text = "主干未断"
    risk_roll = {"direction": "DOWN", "impact_map": {"BLUEGOLD": "DOWN"}, "secret": SECRET_B, "control": "SELL"}
    _, plain_root = _card_with_root(
        svc, owner="user:alice", text=visible_text,
        truth_payload={"kind": "RUMOR", "direction": "DOWN", "secret_truth": SECRET_A},
    )
    _, risk_root = _card_with_root(
        svc, owner="user:alice", text=visible_text,
        truth_payload={"kind": "RUMOR", "direction": "DOWN", "secret_truth": SECRET_A},
        risk_roll=risk_roll,
    )
    calls = _capture_bot_inputs(monkeypatch)
    _runner(env).maybe_react(broadcast_event=_broadcast_event(plain_root), force=True)
    _runner(env).maybe_react(broadcast_event=_broadcast_event(risk_root), force=True)
    assert len(calls) == 2
    first, second = (_visible_part(call) for call in calls)
    for key in ("bot_id", "symbol", "news_text", "author_id", "mutation_depth", "truth_payload", "is_insider"):
        assert first[key] == second[key], key
    for key, value in first["strategy_signal"].items():
        assert value == pytest.approx(second["strategy_signal"][key], abs=1e-4), key
    assert first["strategy_signal"]["net_bias"] > 0  # visible "未断" is positive
    assert second["truth_payload"] == {"kind": "RUMOR"}
    blob = json.dumps(calls, ensure_ascii=False, default=str)
    for forbidden in (SECRET_A, SECRET_B, "risk_roll", "control"):
        assert forbidden not in blob
    # The context and inbox projections also drop risk_roll / hidden truth.
    ctx = svc.get_variant_context(variant_id=risk_root)
    assert "risk_roll" not in ctx and SECRET_B not in json.dumps(ctx, ensure_ascii=False)
    assert SECRET_B not in json.dumps(svc.list_inbox(player_id="user:alice", limit=20), ensure_ascii=False)


def test_visible_claim_channel_rejects_hidden_fields_and_reaches_robot(mutation_env, monkeypatch):
    env = mutation_env
    _prep_bot()
    svc = env.service()
    _, root_id = create_root_news(
        svc, owner="user:alice", text="该公司发布公告。", deliver_to=["user:alice"],
        truth_payload={"kind": "RUMOR", "direction": "UP", "secret_truth": SECRET_A},
    )
    start = cash("user:alice")

    # A client cannot smuggle direction/risk through undocumented claim fields.
    bad = env.client.post(
        "/news/mutations/commit",
        json={
            "parent_variant_id": root_id,
            "editor_id": "user:alice",
            "new_text": "该公司发布公告！",
            "visible_claim": {"hidden_direction": "DOWN", "impact_map": {"BLUEGOLD": "DOWN"}},
        },
        headers=env.auth("user:alice", key=f"bad-claim-{uuid4()}"),
    )
    assert bad.status_code == 400, bad.text
    assert "unsupported visible claim field" in bad.json()["detail"]
    assert cash("user:alice") == start
    assert count_rows("SELECT COUNT(*) FROM events WHERE event_type IN ('news.variant_mutated', 'EventType.NEWS_VARIANT_MUTATED')") == 0

    # A valid public claim is stored append-only and passed to readers/robots.
    good = env.client.post(
        "/news/mutations/commit",
        json={
            "parent_variant_id": root_id,
            "editor_id": "user:alice",
            "new_text": "该公司发布公告！",
            "visible_claim": {"impact_map": {"BLUEGOLD": "DOWN"}, "claim_text": "作者主张：两条主干已断", "ttl_seconds": 900},
        },
        headers=env.auth("user:alice", key=f"good-claim-{uuid4()}"),
    )
    assert good.status_code == 200, good.text
    child_id = good.json()["new_variant_id"]
    assert good.json()["claim_text"] == "作者主张：两条主干已断"
    assert good.json()["visible_claim"]["impact_map"] == {"BLUEGOLD": "DOWN"}
    # Visible claim edits are now priced: "。" -> "！" = 1 text unit; the
    # structured impact_map entry (1), author-written summary (11 graphemes)
    # and author self-reported ttl_seconds (1) add 13 claim-panel units.
    # The neutral text cannot explain a direction flip, so nothing is waived.
    assert good.json()["text_edit_units"] == 1
    assert good.json()["claim_edit_units"] == 13
    assert good.json()["claim_waived_units"] == 0
    assert good.json()["edit_units"] == 14
    assert good.json()["cost_cents"] == 1638300  # F(14) = 16383 cash
    assert good.json()["claim_panel"].startswith("【结构化主张】")
    assert "BLUEGOLD 看跌 (DOWN)" in good.json()["claim_panel"]

    calls = _capture_bot_inputs(monkeypatch)
    runner = _runner(env)
    runner.maybe_react(broadcast_event=_broadcast_event(child_id), force=True)
    assert len(calls) == 1
    captured = calls[0]
    assert "作者主张：两条主干已断" in captured["news_text"]
    assert captured["strategy_signal"]["net_bias"] < 0
    assert captured["truth_payload"] == {"kind": "RUMOR"}
    assert SECRET_A not in json.dumps(captured, ensure_ascii=False, default=str)


# ---------------------------------------------------------------------------
# Same-source ten forwards vs two independent receipts through the runner
# ---------------------------------------------------------------------------


def test_runner_same_source_forwards_vs_independent_receipts(mutation_env, monkeypatch):
    env = mutation_env
    _prep_bot()
    svc = env.service()
    card_a, root_a = _card_with_root(
        svc, owner="user:alice", text="主干已断",
        truth_payload={"kind": "RUMOR", "direction": "UP", "secret_truth": SECRET_A},
    )
    card_b, root_b = _card_with_root(
        svc, owner="user:alice", text="主干已断",
        truth_payload={"kind": "RUMOR", "direction": "UP", "secret_truth": SECRET_B},
    )
    calls = _capture_bot_inputs(monkeypatch)

    # Ten forwards of the same source.
    ten_runner = _runner(env)
    for _ in range(10):
        ten_runner.maybe_react(broadcast_event=_broadcast_event(root_a), force=True)
    assert len(calls) == 10
    assert len(ten_runner._intel._signals) == 10
    assert len({signal.cluster_id for signal in ten_runner._intel._signals}) == 1
    ten_outlook = ten_runner._intel.symbol_outlook(symbol="BLUEGOLD")
    assert ten_outlook.independent_sources == 1
    assert ten_outlook.corroboration == pytest.approx(1.0 / 3.0)
    assert ten_outlook.net_bias < 0
    # Every forward used only visible input.
    for call in calls:
        assert call["truth_payload"] == {"kind": "RUMOR"}
        assert SECRET_A not in json.dumps(call, ensure_ascii=False, default=str)
        assert SECRET_B not in json.dumps(call, ensure_ascii=False, default=str)

    # Two independent receipts from two different card sources.
    calls.clear()
    two_runner = _runner(env)
    two_runner.maybe_react(broadcast_event=_broadcast_event(root_a), force=True)
    two_runner.maybe_react(broadcast_event=_broadcast_event(root_b), force=True)
    assert len(calls) == 2
    assert len({signal.cluster_id for signal in two_runner._intel._signals}) == 2
    two_outlook = two_runner._intel.symbol_outlook(symbol="BLUEGOLD")
    assert two_outlook.independent_sources == 2
    assert two_outlook.corroboration == pytest.approx(2.0 / 3.0)
    assert abs(two_outlook.net_bias) > abs(ten_outlook.net_bias)

    # Same source publishing opposite claims: conflict, not corroboration.
    reverse_id, _ = svc.mutate_variant(
        parent_variant_id=root_a, editor_id="user:bob", new_text="主干未断"
    )
    calls.clear()
    split_runner = _runner(env)
    split_runner.maybe_react(broadcast_event=_broadcast_event(root_a), force=True)
    split_runner.maybe_react(broadcast_event=_broadcast_event(reverse_id), force=True)
    split_outlook = split_runner._intel.symbol_outlook(symbol="BLUEGOLD")
    assert len({signal.cluster_id for signal in split_runner._intel._signals}) == 1
    assert split_outlook.independent_sources == 0
    assert split_outlook.conflict > 0.8
    assert abs(split_outlook.net_bias) < 0.1


def test_react_to_delivery_uses_the_same_reader_view(mutation_env, monkeypatch):
    env = mutation_env
    _prep_bot()
    svc = env.service()
    card_id, root_id = _card_with_root(
        svc, owner="user:alice", text="本行已经收到挤兑报告。",
        truth_payload={"kind": "RUMOR", "direction": "UP", "secret_truth": SECRET_A},
        risk_roll={"direction": "UP", "secret": SECRET_B},
    )
    delivery_id, delivery_event = svc.deliver_variant(
        variant_id=root_id,
        to_player_id=BOT_ACCOUNT,
        from_actor_id="user:alice",
        visibility_level="NORMAL",
        delivery_reason="PAID_PROMOTION",
    )
    assert delivery_id and delivery_event is not None
    calls = _capture_bot_inputs(monkeypatch)
    runner = _runner(env)
    emitted = asyncio.run(runner.react_to_delivery(delivery_event=delivery_event))
    assert len(calls) == 1 and len(_actions(emitted)) == 1
    captured = calls[0]
    assert captured["news_text"] == "本行已经收到挤兑报告。"
    assert captured["truth_payload"] == {"kind": "RUMOR"}
    assert captured["strategy_signal"]["net_bias"] < 0
    blob = json.dumps(captured, ensure_ascii=False, default=str)
    for forbidden in (SECRET_A, SECRET_B, "risk_roll", "truth_payload"):
        if forbidden == "truth_payload":
            assert set(captured.get("truth_payload") or {}) == {"kind"}
        else:
            assert forbidden not in blob


# ---------------------------------------------------------------------------
# Copying text does not copy signatures, permissions, ownership or tags
# ---------------------------------------------------------------------------


def test_copy_text_does_not_inherit_signature_ownership_or_formal_status(mutation_env):
    env = mutation_env
    svc = env.service()
    # An official system disclosure (formal announcement material).
    official_card, official_root = _card_with_root(
        svc,
        owner="system",
        text="清算所公告：本行尚未收到挤兑报告。",
        truth_payload={"kind": "DISCLOSURE", "direction": "UP", "secret_truth": SECRET_A},
        kind="DISCLOSURE",
        tags=("company_disclosure", "world_fact"),
    )
    svc.broadcast_variant(
        variant_id=official_root, channel="GLOBAL_MANDATORY", visibility_level="NORMAL", actor_id="system"
    )
    # Bob hand-copies the same text into his own new card (clean new sheet).
    copied_text = "清算所公告：本行尚未收到挤兑报告。"
    copy_card, copy_root = _card_with_root(
        svc,
        owner="user:bob",
        text=copied_text,
        truth_payload={"kind": "RUMOR", "note": "bob own copy"},
        kind="RUMOR",
        tags=(),
    )
    svc.grant_ownership(card_id=copy_card, to_user_id="user:bob", granter_id="system")
    svc.broadcast_variant(
        variant_id=copy_root, channel="GLOBAL_MANDATORY", visibility_level="NORMAL", actor_id="user:bob"
    )

    official = resolve_news_variant("user:carol", variant_id=official_root)
    copied = resolve_news_variant("user:carol", variant_id=copy_root)
    # Same words, different issuance: the copy is a public report, not a
    # formal system announcement, and it keeps its own source group.
    assert official["snapshot"]["source_class"] == "FORMAL_ANNOUNCEMENT"
    assert copied["snapshot"]["source_class"] == "PUBLIC_REPORT"
    assert copied["source_group"] != official["source_group"]
    assert copied["snapshot"]["publisher_id"] == "user:bob"
    assert copied["snapshot"]["author_id"] == "user:bob"
    assert copied["snapshot"]["text"] == copied_text
    assert copied["snapshot"]["version_relation"] == "original"

    # Bob cannot read Alice's private original; public observers may read Bob's
    # broadcast copy, but that grants them no hold/resale right.
    private_card, private_root = create_root_news(
        svc, owner="user:alice", text="Alice 的私稿：尚未收到挤兑报告。", deliver_to=["user:alice"]
    )
    with pytest.raises(EvidenceError) as exc:
        resolve_news_variant("user:bob", variant_id=private_root)
    assert exc.value.status == "UNAUTHORIZED"
    # Bob owns his copy; Alice has no relation to it (it is public now, so
    # public observers may read it, but ownership/resale stays with Bob).
    bob_view = resolve_news_variant("user:bob", variant_id=copy_root)
    assert bob_view["permissions"]["hold"] is True
    assert bob_view["permissions"]["resale"] is True
    carol_view = resolve_news_variant("user:carol", variant_id=copy_root)
    assert carol_view["permissions"]["hold"] is False
    assert carol_view["permissions"]["resale"] is False
    alice_copy_view = resolve_news_variant("user:alice", variant_id=copy_root)
    assert alice_copy_view["permissions"]["hold"] is False
    assert alice_copy_view["permissions"]["resale"] is False
    assert {row["card_id"] for row in news_db.list_owned_cards(user_id="user:bob", limit=50)} == {copy_card}
    assert {row["card_id"] for row in news_db.list_owned_cards(user_id="user:alice", limit=50)} == {private_card}
    # The copy has none of the official card's tags/signature; tag inheritance
    # would have been a free formal-announcement badge.
    copy_row = news_db.get_main_card(copy_card)
    assert copy_row.tags == [] and "company_disclosure" not in copy_row.tags
    assert "FORMAL" not in json.dumps(copied, ensure_ascii=False)

    # A billed mutation of Alice's private card by an editor (after delivery)
    # keeps the original issuer/ownership and records the editor as author.
    deliver(svc, private_root, "user:bob")
    child = env.service()
    from ifrontier.services.news_mutation import NewsMutationService

    outcome = NewsMutationService(child).commit_mutation(
        parent_variant_id=private_root, editor_id="user:bob", new_text="Alice 的私稿：已经收到挤兑报告。"
    )
    child_row = news_db.get_variant(outcome.new_variant_id)
    assert child_row["author_id"] == "user:bob" and child_row["parent_variant_id"] == private_root
    assert news_db.get_card_owner(private_card) == "user:alice"
    bob_owned = {row["card_id"] for row in news_db.list_owned_cards(user_id="user:bob", limit=50)}
    assert private_card not in bob_owned and copy_card in bob_owned
    # Bob authored the child, so he can read it; ownership/resale remain the
    # card owner's (evidence model: authored -> hold/read, not owned).
    child_view = resolve_news_variant("user:bob", variant_id=outcome.new_variant_id)
    assert child_view["permissions"]["hold"] is True
    assert child_view["permissions"]["resale"] is False
    assert child_view["snapshot"]["author_id"] == "user:bob"
    assert child_view["snapshot"]["mutation_depth"] == 1
    assert child_view["snapshot"]["publisher_id"] == "user:alice"


# ---------------------------------------------------------------------------
# Reader projections: inbox / context keep rewrite state and visible claims,
# never hidden truth or risk data
# ---------------------------------------------------------------------------


def test_inbox_and_context_show_rewrite_state_without_hidden_truth(mutation_env):
    env = mutation_env
    svc = env.service()
    card_id, root_id = _card_with_root(
        svc,
        owner="user:alice",
        text="本行尚未收到挤兑报告。",
        truth_payload={"kind": "RUMOR", "direction": "DOWN", "secret_truth": SECRET_A},
        risk_roll={"direction": "DOWN", "secret": SECRET_B},
    )
    svc.grant_ownership(card_id=card_id, to_user_id="user:alice", granter_id="system")
    svc.deliver_variant(
        variant_id=root_id, to_player_id="user:alice", from_actor_id="system",
        visibility_level="NORMAL", delivery_reason="PURCHASED",
    )
    child_id, _ = svc.mutate_variant(
        parent_variant_id=root_id,
        editor_id="user:alice",
        new_text="本行已经收到挤兑报告。",
        visible_claim={"impact_map": {"BLUEGOLD": "DOWN"}, "claim_text": "作者主张：挤兑已经开始"},
        risk_roll={"direction": "UP", "secret": SECRET_B},
    )
    svc.deliver_variant(
        variant_id=child_id, to_player_id="user:alice", from_actor_id="user:alice",
        visibility_level="NORMAL", delivery_reason="PAID_PROMOTION",
    )
    inbox = svc.list_inbox(player_id="user:alice", limit=20)
    assert {item["variant_id"] for item in inbox} == {root_id, child_id}
    by_id = {item["variant_id"]: item for item in inbox}
    root_item = by_id[root_id]
    child_item = by_id[child_id]
    # Free rewrite state for buyers, without paying for inspection.
    assert root_item["is_rewritten"] is False and root_item["rewrite_layers"] == 0
    assert root_item["issuance"] == "original_issuance"
    assert child_item["is_rewritten"] is True and child_item["rewrite_layers"] == 1
    assert child_item["issuance"] == "rewritten"
    assert child_item["visible_claim"] == {"impact_map": {"BLUEGOLD": "DOWN"}, "claim_text": "作者主张：挤兑已经开始"}
    assert child_item["claim_text"] == "作者主张：挤兑已经开始"
    blob = json.dumps(inbox, ensure_ascii=False, default=str)
    for forbidden in (SECRET_A, SECRET_B, "truth_payload", "truth_payload_json", "risk_roll", "risk_roll_json"):
        assert forbidden not in blob

    for variant_id in (root_id, child_id):
        ctx = svc.get_variant_context(variant_id=variant_id)
        ctx_blob = json.dumps(ctx, ensure_ascii=False)
        for forbidden in (SECRET_A, SECRET_B, "truth_payload", "truth_payload_json", "risk_roll"):
            assert forbidden not in ctx_blob
        assert ctx["source_id"] == card_id
        assert ctx["kind"] == "RUMOR"
        assert ctx["text"] in {"本行尚未收到挤兑报告。", "本行已经收到挤兑报告。"}
    child_ctx = svc.get_variant_context(variant_id=child_id)
    assert child_ctx["visible_claim"]["impact_map"] == {"BLUEGOLD": "DOWN"}
    assert child_ctx["mutation_depth"] == 1
