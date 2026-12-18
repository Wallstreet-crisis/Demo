"""New-default-rate shark rewrite tiers, inspection pricing and real app entry.

Runs against actual code defaults: mutation p=0.10/r=1.10, inspection
p=0.05/r=1.08.  No pricing env override is set in this module.  The old linear
A-G test (``test_shark_cable_market_stage2.py``) is untouched.
"""
from __future__ import annotations

import json
import random
from typing import Any, Dict, List, Optional

import pytest

import shark_pricing_support as sp
from market_reaction_support import (
    WorldEnv,
    in_room,
    orders_for,
    query,
    t,
)
from room_scenario_support import room_env  # noqa: F401
from world_template_support import world_env  # noqa: F401

from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite.db import room_id_var
from ifrontier.infra.sqlite.ledger import get_snapshot
from ifrontier.services.market_maker import MarketMakerConfig
from ifrontier.services.matching import submit_limit_order
from ifrontier.services.news_mutation import NewsMutationError, NewsMutationService


@pytest.fixture(autouse=True)
def _no_model_calls(monkeypatch: pytest.MonkeyPatch) -> Any:
    calls: List[Dict[str, Any]] = []

    def _forbidden(**kwargs: Any):
        calls.append(dict(kwargs))
        raise AssertionError("LLM must not be called by this scenario")

    monkeypatch.setattr("ifrontier.services.commonbot._llm_decide_from_news", _forbidden)
    yield calls
    assert calls == []


def _assert_new_mutation_pricing(q: Dict[str, Any]) -> None:
    pricing = q["pricing"]
    assert pricing["version"] == "cumulative-cents-v3"
    assert pricing["first_char_cash"] == pytest.approx(0.10, abs=1e-12)
    assert pricing["growth_ratio"] == pytest.approx(1.10, abs=1e-12)
    assert pricing["first_char_cents"] == 10
    expected = (
        sp.expected_cumulative_cents(q["units_after"], 10, "1.10")
        - sp.expected_cumulative_cents(q["units_before"], 10, "1.10")
    )
    assert q["cost_cents"] == expected


def _assert_new_inspection_pricing(q: Dict[str, Any]) -> None:
    pricing = q["pricing"]
    assert pricing["version"] == "cumulative-cents-v3"
    assert pricing["first_char_cash"] == pytest.approx(0.05, abs=1e-12)
    assert pricing["growth_ratio"] == pytest.approx(1.08, abs=1e-12)
    assert pricing["first_char_cents"] == 5
    if q["units_after"] != q["units_before"]:
        expected = (
            sp.expected_cumulative_cents(q["units_after"], 5, "1.08")
            - sp.expected_cumulative_cents(q["units_before"], 5, "1.08")
        )
        assert q["cost_cents"] == expected
    else:
        assert q["cost_cents"] == 0


def _single_tier_run(world_env: WorldEnv, monkeypatch: pytest.MonkeyPatch, tier_key: str) -> Dict[str, Any]:
    spec = sp.SOURCE_TIER_TEXTS[tier_key]
    env = sp.bootstrap_story(
        world_env,
        monkeypatch,
        label=f"tier-{tier_key}",
        seed=sp.SEED,
        source_text=spec["source"],
    )
    sp.open_story_market(env, monkeypatch)
    sp.deliver_source_to_editors(env, [sp.ALICE], at_seconds=170)
    sp.set_clock(monkeypatch, 190)
    with in_room(env.room):
        sell_order_id, _ = submit_limit_order(
            account_id=sp.ALICE, symbol="AAA", side="SELL",
            price=sp.FRONT_RUN_LIMIT, quantity=sp.FRONT_RUN_QTY,
        )
    mut = sp.mutate_charged(
        env,
        parent_variant_id=env.source_variant or "",
        editor_id=sp.ALICE,
        new_text=spec["target"],
        visible_claim=spec["claim"],
        at_seconds=200,
    )
    reader = sp.reader_signal(env, mut["new_variant_id"], at_seconds=210)
    deliveries = sp.deliver_events(
        env,
        mut["new_variant_id"],
        sp.BELIEVERS,
        from_actor_id=sp.ALICE,
        reason="INTELLIGENCE:final-version",
        at_seconds=205,
    )
    sp.set_clock(monkeypatch, 240)
    with in_room(env.room):
        buy_order_id, _ = submit_limit_order(
            account_id=sp.ALICE, symbol="AAA", side="BUY",
            price=sp.BUY_BACK_LIMIT, quantity=sp.FRONT_RUN_QTY,
        )
    sp.emit_inspection_to_humans(env, monkeypatch, 210)
    finish = sp.finish_story(env, monkeypatch)
    last_price = sp.get_final_last_price(env)
    record = sp.base_record(
        env,
        scenario=f"tier:{tier_key}",
        seed=sp.SEED,
        last_price=last_price,
        mutation_fee=mut["cost_cash"],
        promotion_fee=0.0,
        fake_variant=mut["new_variant_id"],
        public_variant=finish["public_variant"],
        promo=None,
        broadcast=None,
        quote_pricing=mut["quote"]["pricing"],
        extra={
            "tier": tier_key,
            "quote": mut["quote"],
            "outcome": mut["outcome"],
            "reader": reader,
            "bot_deliveries": deliveries,
            "sell_order_id": sell_order_id,
            "buy_order_id": buy_order_id,
            "final_quotes": finish["final_quotes"],
            "total_editorial_fee": mut["cost_cash"],
            "editorial_steps": [{"editor": sp.ALICE, **mut}],
        },
    )
    sp.quote_debit_check(record)
    return record


def test_new_default_rates_and_tier_quotes(world_env: WorldEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    """Tier table: 1u short, ordinary 10-25u, long 40-60u, shark 69-80u."""

    records: Dict[str, Dict[str, Any]] = {}
    for tier in ("short", "ordinary", "long", "shark"):
        rec = _single_tier_run(world_env, monkeypatch, tier)
        q = rec["quote"]
        _assert_new_mutation_pricing(q)
        spec = sp.SOURCE_TIER_TEXTS[tier]
        lo, hi = spec["unit_range"]
        assert q["edit_units"] == q["text_edit_units"] + q["claim_edit_units"]
        assert q["edit_units"] == q["units_after"] - q["units_before"]
        assert q["units_before"] == 0
        assert lo <= q["edit_units"] <= hi, (tier, q["edit_units"], lo, hi)
        assert rec["mutation_fee"] == pytest.approx(q["cost_cents"] / 100.0, abs=1e-9)
        assert rec["alice"]["fees"]["mutation_fee"] == pytest.approx(rec["mutation_fee"], abs=1e-9)

        reader = rec["reader"]
        assert reader["direction_map"].get("AAA", 0.0) < 0.0
        assert "AAA" in reader["symbols"]
        assert reader["hidden_marker_leaked"] is False
        assert reader["truth_payload_exposed"] is False
        if tier == "short":
            assert q["text_edit_units"] == 1
            assert q["claim_edit_units"] == 0
            assert reader["visible_claim"] in (None, {})
            assert reader["body_polarity"] == pytest.approx(-1.0, abs=1e-9)
            # The direction comes from deleting 未 inside the sentence, not
            # from trailing punctuation or a hidden truth field.
            assert "。" not in spec["source"][: spec["source"].index("未")]
        else:
            assert q["claim_edit_units"] > 0
            claim = spec["claim"]
            assert claim is not None and reader["impact_map"].get("AAA") == "DOWN"
            assert reader["visible_claim_text"] == claim["claim_text"]
            assert reader["visible_claim"]["impact_map"] == claim["impact_map"]
            if tier in {"ordinary", "long"}:
                assert reader["body_polarity"] < 0.0

        for bot in sp.BELIEVERS:
            assert rec["bots"][bot]["fake_actions"], (tier, bot)
            assert rec["bots"][bot]["fake_actions"][0] == "SELL"
        assert rec["alice"]["sell_qty"] == pytest.approx(sp.FRONT_RUN_QTY, abs=1e-9)
        assert rec["alice"]["buy_qty"] == pytest.approx(sp.FRONT_RUN_QTY, abs=1e-9)
        assert rec["common"]["evidence_pack_ok"] is True
        assert rec["common"]["evidence_pack_groups"] == 2
        assert rec["common"]["world_fact_before"] == rec["common"]["world_fact_after"]
        assert rec["common"]["world_fact_internal_state"] == "UNDISCLOSED"
        assert rec["common"]["plan_status"] == "COMPLETED"
        assert all(
            d["delivery_reason"] == "INTELLIGENCE:final-version"
            for d in rec["fake_deliveries"]
        )
        records[tier] = rec

    # Independent cost monotonicity from the published new-default formula.
    assert records["short"]["mutation_fee"] == pytest.approx(0.10, abs=1e-9)
    assert records["shark"]["mutation_fee"] == pytest.approx(2047.40, abs=1e-9)
    assert records["short"]["mutation_fee"] < records["ordinary"]["mutation_fee"] < records["long"]["mutation_fee"] < records["shark"]["mutation_fee"]
    # Reader judgments are negative at every tier; the economic results differ
    # (fees and round-trip P&L) because the prices differ.
    for tier, rec in records.items():
        assert rec["alice"]["buy_avg"] is not None and rec["alice"]["sell_avg"] is not None
    print("SHARK_PRICING_TIERS=" + json.dumps(
        {
            tier: {
                "units": rec["quote"]["edit_units"],
                "text_units": rec["quote"]["text_edit_units"],
                "claim_units": rec["quote"]["claim_edit_units"],
                "cost_cents": rec["quote"]["cost_cents"],
                "mutation_fee": rec["mutation_fee"],
                "alice_abs_pnl": rec["alice"]["abs_pnl"],
                "alice_vs_hold": rec["alice"]["vs_hold"],
                "last_price": rec["alice"]["last_price"],
            }
            for tier, rec in records.items()
        },
        ensure_ascii=False,
    ))


def test_multi_editor_long_form_handoff_authorization_and_cumulative_billing(
    world_env: WorldEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = sp.bootstrap_story(
        world_env,
        monkeypatch,
        label="tier-multi",
        seed=sp.SEED,
        source_text=sp.MULTI_BASE,
    )
    sp.open_story_market(env, monkeypatch)
    sp.deliver_source_to_editors(env, [sp.ALICE], at_seconds=170)
    sp.set_clock(monkeypatch, 190)
    with in_room(env.room):
        submit_limit_order(
            account_id=sp.ALICE, symbol="AAA", side="SELL",
            price=sp.FRONT_RUN_LIMIT, quantity=sp.FRONT_RUN_QTY,
        )
    # Bob cannot quote before a real handoff gives him read access.
    sp.set_clock(monkeypatch, 195)
    bob_before = sp.snapshot(env.room, "user:bob")
    with pytest.raises(NewsMutationError) as excinfo:
        with in_room(env.room):
            NewsMutationService(env.news).quote_mutation(
                parent_variant_id=env.source_variant or "",
                editor_id="user:bob",
                new_text=sp.MULTI_FINAL_TEXT,
                now=t(195),
            )
    assert excinfo.value.status_code in {403, 404}
    assert sp.snapshot(env.room, "user:bob") == bob_before

    prev_variant = env.source_variant or ""
    prev_text = sp.MULTI_BASE
    steps: List[Dict[str, Any]] = []
    for idx, editor in enumerate(sp.EDITORS):
        handoff_record = None
        if idx > 0:
            handoff_record = sp.handoff(
                env,
                variant_id=prev_variant,
                from_editor=sp.EDITORS[idx - 1],
                to_editor=editor,
                at_seconds=200 + (idx * 2) - 1,
            )
        segments = prev_text.split("；")
        segments[idx] = sp.MULTI_REPLACEMENTS[idx]
        next_text = "；".join(segments)
        mut = sp.mutate_charged(
            env,
            parent_variant_id=prev_variant,
            editor_id=editor,
            new_text=next_text,
            visible_claim=None,
            at_seconds=200 + (idx * 2),
        )
        q = mut["quote"]
        _assert_new_mutation_pricing(q)
        assert q["units_before"] == 0, "each editor starts their own cumulative at zero"
        assert q["edit_units"] == sp.MULTI_EXPECTED_UNITS[idx], (idx, q["edit_units"])
        assert q["units_after"] == sp.MULTI_EXPECTED_UNITS[idx]
        assert q["claim_edit_units"] == 0
        assert mut["cost_cash"] == pytest.approx(q["cost_cents"] / 100.0, abs=1e-9)
        assert mut["cash_before"] - mut["cash_after"] == pytest.approx(mut["cost_cash"], abs=1e-9)
        steps.append(
            {
                "editor": editor,
                "handoff": handoff_record,
                "quote": q,
                "outcome": mut["outcome"],
                "variant_id": mut["new_variant_id"],
                "cost_cash": mut["cost_cash"],
            }
        )
        prev_text = next_text
        prev_variant = mut["new_variant_id"]

    assert prev_text == sp.MULTI_FINAL_TEXT
    final_variant = prev_variant
    reader = sp.reader_signal(env, final_variant, at_seconds=210)
    assert reader["direction_map"].get("AAA", 0.0) < 0.0
    assert reader["body_polarity"] < 0.0
    assert reader["visible_claim"] in (None, {})
    assert reader["hidden_marker_leaked"] is False
    assert reader["truth_payload_exposed"] is False
    deliveries = sp.deliver_events(
        env,
        final_variant,
        sp.BELIEVERS,
        from_actor_id="user:dave",
        reason="INTELLIGENCE:final-version",
        at_seconds=208,
    )
    sp.set_clock(monkeypatch, 240)
    with in_room(env.room):
        submit_limit_order(
            account_id=sp.ALICE, symbol="AAA", side="BUY",
            price=sp.BUY_BACK_LIMIT, quantity=sp.FRONT_RUN_QTY,
        )
    sp.emit_inspection_to_humans(env, monkeypatch, 212)
    finish = sp.finish_story(env, monkeypatch)
    last_price = sp.get_final_last_price(env)
    total_units = sum(s["quote"]["edit_units"] for s in steps)
    total_fee = sum(s["cost_cash"] for s in steps)
    record = sp.base_record(
        env,
        scenario="tier:multi_editor",
        seed=sp.SEED,
        last_price=last_price,
        mutation_fee=steps[0]["cost_cash"],  # Alice's own first-editor charge
        promotion_fee=0.0,
        fake_variant=final_variant,
        public_variant=finish["public_variant"],
        promo=None,
        broadcast=None,
        quote_pricing=steps[-1]["quote"]["pricing"],
        extra={
            "tier": "multi_editor",
            "steps": steps,
            "total_editorial_fee": total_fee,
            "alice_mutation_fee": steps[0]["cost_cash"],
            "total_units": total_units,
            "reader": reader,
            "bot_deliveries": deliveries,
            "final_quotes": finish["final_quotes"],
            "handoff_count": sum(1 for s in steps if s["handoff"]),
        },
    )
    sp.quote_debit_check(record)
    assert total_units == 83
    assert total_units == sum(sp.MULTI_EXPECTED_UNITS)
    assert [s["quote"]["edit_units"] for s in steps] == list(sp.MULTI_EXPECTED_UNITS)
    assert all(s["handoff"] is not None for s in steps[1:])
    assert record["handoff_count"] == 3
    assert all(
        h["from_editor"] == sp.EDITORS[i] and h["to_editor"] == sp.EDITORS[i + 1]
        for i, h in enumerate(s["handoff"] for s in steps[1:])
    )
    # Four people each pay first-block prices; compare with one person paying
    # the cumulative price for the same 83 units.  This is rate arithmetic, not
    # a profit assumption.
    single_83_fee = sp.expected_cumulative_cents(83, 10, "1.10") / 100.0
    assert total_fee < single_83_fee
    print("SHARK_MULTI_BOT_ACTIONS=" + json.dumps(
        {bot: record["bots"][bot]["fake_actions"] for bot in sp.BOTS},
        ensure_ascii=False,
    ))
    for bot in sp.BELIEVERS:
        assert record["bots"][bot]["fake_actions"], f"{bot} must judge the final long-form version"
    assert 0.0 <= record["alice"]["buy_qty"] <= sp.FRONT_RUN_QTY + 1e-9
    assert record["common"]["evidence_pack_ok"] is True
    assert record["common"]["evidence_pack_groups"] == 2
    assert record["common"]["world_fact_before"] == record["common"]["world_fact_after"]
    print("SHARK_MULTI_EDITOR=" + json.dumps(
        {
            "per_editor": [
                {
                    "editor": s["editor"],
                    "units": s["quote"]["edit_units"],
                    "cost_cash": s["cost_cash"],
                    "units_before": s["quote"]["units_before"],
                    "units_after": s["quote"]["units_after"],
                }
                for s in steps
            ],
            "total_units": total_units,
            "total_fee": total_fee,
            "single_83_fee": single_83_fee,
            "alice_abs_pnl": record["alice"]["abs_pnl"],
            "alice_vs_hold": record["alice"]["vs_hold"],
        },
        ensure_ascii=False,
    ))


def test_inspection_uses_new_default_rate_and_charges_only_new_units(
    world_env: WorldEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = sp.SOURCE_TIER_TEXTS["short"]
    env = sp.bootstrap_story(
        world_env, monkeypatch, label="tier-inspect", seed=sp.SEED, source_text=spec["source"]
    )
    sp.open_story_market(env, monkeypatch)
    sp.deliver_source_to_editors(env, [sp.ALICE], at_seconds=170)
    mut = sp.mutate_charged(
        env,
        parent_variant_id=env.source_variant or "",
        editor_id=sp.ALICE,
        new_text=spec["target"],
        visible_claim=None,
        at_seconds=200,
    )
    child = mut["new_variant_id"]
    sp.deliver_events(env, child, ["user:bob"], from_actor_id=sp.ALICE, reason="INTELLIGENCE:inspect-copy", at_seconds=201, react_bots=False)
    svc = NewsMutationService(env.news)
    bob0 = sp.snapshot(env.room, "user:bob")["cash"]
    with in_room(env.room):
        q1 = svc.quote_inspection(
            variant_id=child, player_id="user:bob", layer=1,
            window_start=0, window_length=5, now=t(202),
        )
    _assert_new_inspection_pricing(q1)
    assert q1["edit_units"] == 5
    assert q1["units_before"] == 0 and q1["units_after"] == 5
    assert q1["cost_cents"] == 29  # design table: 5 inspection units
    with in_room(env.room):
        o1 = svc.commit_inspection(
            variant_id=child, player_id="user:bob", layer=1,
            window_start=0, window_length=5, quote_id=q1["quote_id"],
            max_spend_cash=100.0, now=t(202),
        )
    bob1 = sp.snapshot(env.room, "user:bob")["cash"]
    assert bob0 - bob1 == pytest.approx(o1.cost_cash, abs=1e-9)
    assert o1.cost_cents == 29 and o1.units_charged == 5
    assert o1.replayed is False
    # Same exact window is already bought: quote and replay are free.
    with in_room(env.room):
        q2 = svc.quote_inspection(
            variant_id=child, player_id="user:bob", layer=1,
            window_start=0, window_length=5, now=t(203),
        )
    _assert_new_inspection_pricing(q2)
    assert q2["edit_units"] == 0 and q2["cost_cents"] == 0
    with in_room(env.room):
        o2 = svc.commit_inspection(
            variant_id=child, player_id="user:bob", layer=1,
            window_start=0, window_length=5, quote_id=q2["quote_id"],
            max_spend_cash=100.0, now=t(203),
        )
    assert o2.replayed is True and o2.cost_cents == 0 and o2.cost_cash == 0.0
    assert sp.snapshot(env.room, "user:bob")["cash"] == pytest.approx(bob1, abs=1e-9)
    # Overlap start=4, length=3 covers old [4] + new [5,6]: only 2 new units.
    with in_room(env.room):
        q3 = svc.quote_inspection(
            variant_id=child, player_id="user:bob", layer=1,
            window_start=4, window_length=3, now=t(204),
        )
    _assert_new_inspection_pricing(q3)
    assert q3["units_before"] == 5
    assert q3["edit_units"] == 2
    assert q3["units_after"] == 7
    with in_room(env.room):
        o3 = svc.commit_inspection(
            variant_id=child, player_id="user:bob", layer=1,
            window_start=4, window_length=3, quote_id=q3["quote_id"],
            max_spend_cash=100.0, now=t(204),
        )
    assert o3.cost_cents == q3["cost_cents"] > 0
    assert sp.snapshot(env.room, "user:bob")["cash"] == pytest.approx(
        bob1 - o3.cost_cash, abs=1e-9
    )
    print("SHARK_INSPECTION=" + json.dumps(
        {
            "first_units": 5,
            "first_cents": q1["cost_cents"],
            "replay_cents": q2["cost_cents"],
            "overlap_new_units": q3["edit_units"],
            "overlap_cents": q3["cost_cents"],
            "pricing": q1["pricing"],
        },
        ensure_ascii=False,
    ))


def test_real_auth_and_room_application_entry_smoke(
    room_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real /rooms, /players/bootstrap, /auth/claim, mutation, propagate, order.

    The source root is seeded through the production /news/cards route with the
    explicit test-only IF_NEWS_ALLOW_DIRECT_CREATE=1 switch; every economic
    action (quote/commit, paid propagate, order) uses the real application,
    real auth middleware, real ledger and real matching.  RoomTestEnv silences
    bot reactions by design, so bots/MM economics is covered by WorldEnv tests.
    """

    sp.clear_pricing_env(monkeypatch)
    room = room_env.create_room(tag="shark-entry")
    room_env.setup_players(
        room,
        {"user:alice": 100_000.0, "user:bob": 100_000.0, "user:carol": 100_000.0},
    )
    alice_token = room_env.token(room, sp.ALICE)
    bob_token = room_env.token(room, "user:bob")
    symbols_resp = room_env.request("GET", "/market/symbols", room=room, expect=200)
    symbols = symbols_resp.json()
    assert symbols, "default room must expose at least one tradable symbol"
    symbol = str(symbols[0])
    monkeypatch.setenv("IF_NEWS_ALLOW_DIRECT_CREATE", "1")
    source = "主干未断，支线抢修中。"
    target = "主干断，支线抢修中。"
    card_resp = room_env.request(
        "POST",
        "/news/cards",
        room=room,
        actor=sp.ALICE,
        json={
            "actor_id": sp.ALICE,
            "kind": "RUMOR",
            "symbols": [symbol],
            "tags": ["shark-entry", "test-seed"],
            "truth_payload": {"hidden_marker": "HIDDEN-TRUTH-MARKER"},
        },
    )
    card_id = card_resp.json()["card_id"]
    root_resp = room_env.request(
        "POST",
        "/news/variants/emit",
        room=room,
        actor=sp.ALICE,
        json={"card_id": card_id, "author_id": sp.ALICE, "text": source},
    )
    root_variant = root_resp.json()["variant_id"]
    assert root_variant

    # Real auth rejection without a token and with another actor's token.
    no_token = room_env.request(
        "POST",
        "/news/mutations/quote",
        room=room,
        json={"parent_variant_id": root_variant, "editor_id": sp.ALICE, "new_text": target},
        expect=(401, 403),
    )
    assert no_token.status_code in {401, 403}
    wrong_actor = room_env.request(
        "POST",
        "/news/mutations/quote",
        room=room,
        actor="user:bob",
        json={"parent_variant_id": root_variant, "editor_id": sp.ALICE, "new_text": target},
        expect=(401, 403),
    )
    assert wrong_actor.status_code in {401, 403}

    quote_resp = room_env.request(
        "POST",
        "/news/mutations/quote",
        room=room,
        actor=sp.ALICE,
        json={"parent_variant_id": root_variant, "editor_id": sp.ALICE, "new_text": target},
    )
    quote = quote_resp.json()
    _assert_new_mutation_pricing(quote)
    assert quote["edit_units"] == 1 and quote["cost_cents"] == 10
    with in_room(room):
        alice_before = float(get_snapshot(sp.ALICE).cash)
    commit_resp = room_env.request(
        "POST",
        "/news/mutations/commit",
        room=room,
        actor=sp.ALICE,
        headers={"Idempotency-Key": "shark-entry-mutate-1"},
        json={
            "parent_variant_id": root_variant,
            "quote_id": quote["quote_id"],
            "editor_id": sp.ALICE,
            "new_text": target,
            "max_spend_cash": 50.0,
        },
    )
    commit = commit_resp.json()
    child_variant = commit["new_variant_id"]
    assert commit["cost_cents"] == 10 and commit["cost_cash"] == pytest.approx(0.10)
    with in_room(room):
        alice_after_mut = float(get_snapshot(sp.ALICE).cash)
    assert alice_before - alice_after_mut == pytest.approx(0.10, abs=1e-9)

    # Social graph setup for the paid-promotion route: two real followers.
    with in_room(room):
        news_db.follow("user:bob", sp.ALICE)
        news_db.follow("user:carol", sp.ALICE)
    with in_room(room):
        before_promo = float(get_snapshot(sp.ALICE).cash)
    promo_resp = room_env.request(
        "POST",
        "/news/propagate",
        room=room,
        actor=sp.ALICE,
        headers={"Idempotency-Key": "shark-entry-promo-1"},
        json={
            "variant_id": child_variant,
            "from_actor_id": sp.ALICE,
            "spend_cash": 5_000.0,
            "limit": 2,
        },
    )
    promo = promo_resp.json()
    assert promo["delivered"] == 2
    with in_room(room):
        after_promo = float(get_snapshot(sp.ALICE).cash)
    promo_charge = before_promo - after_promo
    assert promo_charge == pytest.approx(2_000.0, abs=1e-9)  # prod default 1000/delivery
    receipts = query(
        room,
        "SELECT user_id, delivery_reason, channel, delivery_id FROM news_delivery_receipts "
        "WHERE variant_id = ? ORDER BY rowid",
        (child_variant,),
    )
    assert {r["user_id"] for r in receipts} == {"user:bob", "user:carol"}
    assert all(r["delivery_reason"] == "PAID_PROMOTION" for r in receipts)
    deliveries = query(
        room,
        "SELECT to_player_id, delivery_reason FROM news_deliveries WHERE variant_id = ?",
        (child_variant,),
    )
    assert {d["to_player_id"] for d in deliveries} == {"user:bob", "user:carol"}
    assert all(d["delivery_reason"] == "PAID_PROMOTION" for d in deliveries)

    # Real order through the application route against the room's real book.
    book_resp = room_env.request("GET", f"/orders/book/{symbol}", room=room, expect=200)
    book = book_resp.json()
    asks = book.get("asks") or []
    if asks:
        order_price = float(asks[0]["price"])
    else:
        quote_resp2 = room_env.request("GET", f"/market/quote/{symbol}", room=room, expect=200)
        order_price = float(quote_resp2.json().get("last_price") or 10.0) * 1.01
    order_resp = room_env.request(
        "POST",
        "/orders/limit",
        room=room,
        actor=sp.ALICE,
        json={
            "player_id": "alice",
            "symbol": symbol,
            "side": "BUY",
            "price": order_price,
            "quantity": 1.0,
        },
    )
    order_id = order_resp.json()["order_id"]
    assert order_id
    order_rows = orders_for(room, sp.ALICE)
    placed = next(o for o in order_rows if o["order_id"] == order_id)
    assert placed["symbol"] == symbol and placed["side"] == "BUY"
    assert placed["status"] in {"OPEN", "PARTIAL_FILLED", "FILLED"}
    trades = query(
        room,
        "SELECT trade_id, symbol, price, quantity FROM market_trades WHERE symbol = ? "
        "AND quantity > 0 ORDER BY trade_id DESC LIMIT 5",
        (symbol,),
    )
    # A fill is not required (the order may rest), but if a trade occurred it
    # must be a real matching row.
    if placed["status"] == "FILLED":
        assert any(float(tr["quantity"]) > 0 for tr in trades)
    print("SHARK_ENTRY_SMOKE=" + json.dumps(
        {
            "room": room,
            "symbol": symbol,
            "auth_rejections": [no_token.status_code, wrong_actor.status_code],
            "mutation_units": quote["edit_units"],
            "mutation_cents": quote["cost_cents"],
            "mutation_pricing": quote["pricing"],
            "promotion_delivered": promo["delivered"],
            "promotion_charge": promo_charge,
            "receipts": len(receipts),
            "order_id": order_id,
            "order_status": placed["status"],
            "order_price": order_price,
            "root_token_used": bool(alice_token and bob_token),
            "test_seed_switch": "IF_NEWS_ALLOW_DIRECT_CREATE=1 used only for /news/cards root seeding",
            "bot_reactions": "silenced by RoomTestEnv; covered in WorldEnv counterfactual tests",
        },
        ensure_ascii=False,
    ))
