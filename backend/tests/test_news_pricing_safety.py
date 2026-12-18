"""设计 24 P0: integer-cent pricing safety, new defaults, quote binding.

These tests exercise the *actual code defaults* (mutation 0.10/1.10,
inspection 0.05/1.08) by clearing all pricing env overrides, and explicitly
pin the historical 1.0/2.0 schedule for old-rate stress boundaries.

Policy under test (documented in ``ifrontier.services.news_mutation_pricing``):

* 56 old-rate units fit SQLite INTEGER (quote storable, non-chargeable);
  57 units exceed it and return a clear ``PRICE_OUT_OF_RANGE`` business error
  instead of a bind-time ``OverflowError``.
* Ledger/float exactness is the second bound: amounts above 2**53-1 cents are
  refused at charge time with ``PRICE_LEDGER_PRECISION`` before any side
  effect; quotes that fit both bounds are chargeable.
* Quotes bind the full pricing snapshot; changing any pricing env setting
  invalidates in-flight quotes with ``QUOTE_STALE``.
* Free comparisons and replays of already-purchased inspection coverage are
  never blocked by cost/cumulative bounds.
"""

from __future__ import annotations

import json
import math
import threading
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from news_mutation_support import (
    cash,
    count_rows,
    create_root_news,
    deliver,
    mutation_env,  # noqa: F401  (pytest fixture)
    set_pricing,
    use_code_default_pricing,
)
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import news_mutation as mut_db
from ifrontier.infra.sqlite import schema
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from ifrontier.services.news import NewsService
from ifrontier.services.news_mutation import NewsMutationError, NewsMutationService
from ifrontier.services.news_mutation_pricing import (
    MAX_CHARGEABLE_COST_CENTS,
    MAX_STORED_COST_CENTS,
    _max_window_units,
    _pricing_for,
)
from ifrontier.services.news_patch import edit_distance


ROOT_BASE = "Z" * 8
OLD = {"p": "1.0", "r": "2.0", "inspect_p": "1.0", "inspect_r": "2.0"}

# 设计/24 section 1 table (from zero, cash -> cents), verified through the
# actual code defaults.
MUTATION_TABLE_CENTS = {
    0: 0,
    1: 10,
    5: 61,
    10: 159,
    16: 359,
    20: 573,
    30: 1645,
    40: 4426,
    57: 22776,
    60: 30348,
    69: 71695,
    80: 204740,
    100: 1377961,
    120: 9270807,
}
INSPECTION_TABLE_CENTS = {
    0: 0,
    1: 5,
    5: 29,
    10: 72,
    16: 152,
    20: 229,
    30: 566,
    40: 1295,
    57: 4961,
    60: 6266,
    69: 12588,
    80: 29435,
    100: 137423,
    120: 640750,
}


# ---------------------------------------------------------------------------
# API helpers
# ---------------------------------------------------------------------------


def _quote(env, parent_id: str, new_text: str, *, actor: str = "user:alice"):
    return env.client.post(
        "/news/mutations/quote",
        json={"parent_variant_id": parent_id, "editor_id": actor, "new_text": new_text},
        headers=env.auth(actor, key=f"quote-{uuid4()}"),
    )


def _commit(env, parent_id: str, new_text: str, *, quote_id=None, actor="user:alice", max_spend=None):
    payload = {"parent_variant_id": parent_id, "editor_id": actor, "new_text": new_text}
    if quote_id is not None:
        payload["quote_id"] = quote_id
    if max_spend is not None:
        payload["max_spend_cash"] = max_spend
    return env.client.post(
        "/news/mutations/commit",
        json=payload,
        headers=env.auth(actor, key=f"commit-{uuid4()}"),
    )


def _inspect_quote(env, variant_id: str, *, actor="user:bob", layer=1, start=0, length=1):
    return env.client.post(
        "/news/patches/quote",
        json={
            "variant_id": variant_id,
            "player_id": actor,
            "layer": layer,
            "window_start": start,
            "window_length": length,
        },
        headers=env.auth(actor, key=f"iq-{uuid4()}"),
    )


def _inspect_commit(env, variant_id: str, *, actor="user:bob", layer=1, start=0, length=1, quote_id=None, max_spend=None):
    payload = {
        "variant_id": variant_id,
        "player_id": actor,
        "layer": layer,
        "window_start": start,
        "window_length": length,
    }
    if quote_id is not None:
        payload["quote_id"] = quote_id
    if max_spend is not None:
        payload["max_spend_cash"] = max_spend
    return env.client.post(
        "/news/patches/commit",
        json=payload,
        headers=env.auth(actor, key=f"ic-{uuid4()}"),
    )


def _edit_for_units(units: int, *, base: str = ROOT_BASE) -> str:
    """Text whose visible edit distance from ``base`` is exactly ``units``."""
    return ("a" * units) + base


def _mutation_snapshot_state() -> dict:
    conn = get_connection()
    return {
        "versions": conn.execute("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL").fetchone()[0],
        "quotes": conn.execute("SELECT COUNT(*) FROM news_mutation_quotes").fetchone()[0],
        "progress": conn.execute("SELECT COUNT(*) FROM news_mutation_progress").fetchone()[0],
    }


def _create_inspection_chain(
    env,
    *,
    parent_text: str,
    child_text: str,
    deliver_root_to: tuple[str, ...] = (),
    deliver_child_to: tuple[str, ...] = ("user:bob",),
    owner: str = "user:alice",
):
    svc = env.service()
    card_id, root_id = create_root_news(
        svc, owner=owner, text=parent_text, deliver_to=[owner, *deliver_root_to]
    )
    child_id, _ = svc.mutate_variant(
        parent_variant_id=root_id,
        editor_id=owner,
        new_text=child_text,
    )
    for recipient in deliver_child_to:
        deliver(svc, child_id, recipient, sender=owner)
    return svc, card_id, root_id, child_id


# ---------------------------------------------------------------------------
# 1. New defaults, formula table and env configurability
# ---------------------------------------------------------------------------


def test_actual_code_default_rates_match_design_table(mutation_env, monkeypatch):
    env = mutation_env
    use_code_default_pricing(monkeypatch)
    mutation = _pricing_for("MUTATE")
    inspection = _pricing_for("INSPECT")
    assert mutation.first_char_cents == 10
    assert float(mutation.growth_ratio) == pytest.approx(1.10)
    assert inspection.first_char_cents == 5
    assert float(inspection.growth_ratio) == pytest.approx(1.08)
    assert mutation.public()["version"] == "cumulative-cents-v3"
    assert mutation.public()["first_char_cash"] == 0.10
    assert mutation.public()["growth_ratio"] == 1.10
    assert inspection.public()["first_char_cash"] == 0.05
    assert inspection.public()["growth_ratio"] == 1.08
    assert mutation.public()["max_stored_cost_cents"] == MAX_STORED_COST_CENTS
    assert mutation.public()["max_chargeable_cost_cents"] == MAX_CHARGEABLE_COST_CENTS

    # Pure formula table (design 24): cents rounded half up from F(n).
    assert {n: mutation.cumulative_cents(n) for n in MUTATION_TABLE_CENTS} == MUTATION_TABLE_CENTS
    assert {n: inspection.cumulative_cents(n) for n in INSPECTION_TABLE_CENTS} == INSPECTION_TABLE_CENTS
    assert mutation.cumulative_cents(57) == 22776  # 227.76 cash
    assert inspection.cumulative_cents(57) == 4961  # 49.61 cash

    # Incremental charges telescope exactly: sum of per-unit increments equals
    # the cumulative total, and split vs one-shot pricing is identical.
    for policy, table in ((mutation, MUTATION_TABLE_CENTS), (inspection, INSPECTION_TABLE_CENTS)):
        running = 0
        for n in range(1, 121):
            running += policy.cost_cents(n - 1, n)
        assert running == policy.cumulative_cents(120) == table[120]
        assert policy.cost_cents(0, 69) == table[69]
        assert policy.cost_cents(0, 30) + policy.cost_cents(30, 69) == table[69]

    # Env overrides remain in force; old rates are explicit, not defaults.
    set_pricing(monkeypatch, **OLD)
    old_m = _pricing_for("MUTATE")
    old_i = _pricing_for("INSPECT")
    assert old_m.first_char_cents == 100 and float(old_m.growth_ratio) == pytest.approx(2.0)
    assert old_i.first_char_cents == 100 and float(old_i.growth_ratio) == pytest.approx(2.0)
    assert old_m.cumulative_cents(57) == 100 * ((1 << 57) - 1)

    # Inspection falls back to mutation vars when inspection vars are unset
    # (legacy behavior); mutation fallback to IF_NEWS_MUTATE_CASH_PER_CHAR only
    # supplies the first-unit price.
    set_pricing(monkeypatch, p="0.2", r="1.05", inspect_p=None, inspect_r=None)
    fallback_i = _pricing_for("INSPECT")
    assert fallback_i.first_char_cents == 20 and float(fallback_i.growth_ratio) == pytest.approx(1.05)
    use_code_default_pricing(monkeypatch)
    monkeypatch.setenv("IF_NEWS_MUTATE_CASH_PER_CHAR", "0.5")
    legacy = _pricing_for("MUTATE")
    assert legacy.first_char_cents == 50 and float(legacy.growth_ratio) == pytest.approx(1.10)

    # Real API quote at actual defaults reflects the same snapshot.
    use_code_default_pricing(monkeypatch)
    svc = env.service()
    _, root_id = create_root_news(svc, owner="user:alice", text=ROOT_BASE, deliver_to=["user:alice"])
    resp = _quote(env, root_id, _edit_for_units(5))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["edit_units"] == 5
    assert body["cost_cents"] == 61 and body["cost_cash"] == 0.61
    assert body["chargeable"] is True
    assert body["pricing"]["version"] == "cumulative-cents-v3"
    assert body["pricing"]["first_char_cash"] == 0.10
    assert body["pricing"]["growth_ratio"] == 1.10


# ---------------------------------------------------------------------------
# 2-3. Historical p=1,r=2 overflow boundary: 56 storable, 57 refused cleanly
# ---------------------------------------------------------------------------


def test_old_rate_56_storable_and_57_business_error_through_real_service(mutation_env, monkeypatch):
    env = mutation_env
    set_pricing(monkeypatch, **OLD)
    svc = env.service()
    _, root_id = create_root_news(svc, owner="user:alice", text=ROOT_BASE, deliver_to=["user:alice"])
    parent_text = str(news_db.get_variant(root_id)["text"])
    text56 = _edit_for_units(56)
    text57 = _edit_for_units(57)
    assert edit_distance(parent_text, text56, max_units=4096) == 56
    assert edit_distance(parent_text, text57, max_units=4096) == 57

    before_cash = cash("user:alice")
    before_state = _mutation_snapshot_state()

    # 56 units: 7,205,759,403,792,793,500 cents fits SQLite signed 64-bit and
    # is storable as a valid exact integer-cent quote, but exceeds the float /
    # ledger exact-bound; chargeable is explicitly false.
    q56 = _quote(env, root_id, text56)
    assert q56.status_code == 200, q56.text
    body56 = q56.json()
    assert body56["edit_units"] == 56
    assert body56["cost_cents"] == 7205759403792793500
    assert body56["cost_cents"] <= MAX_STORED_COST_CENTS
    assert body56["cost_cents"] > MAX_CHARGEABLE_COST_CENTS
    assert body56["chargeable"] is False
    assert "OverflowError" not in q56.text
    quote56_id = body56["quote_id"]
    assert mut_db.get_quote(quote56_id) is not None
    assert cash("user:alice") == before_cash
    assert _mutation_snapshot_state()["quotes"] == before_state["quotes"] + 1

    # 57 units: 14,411,518,807,585,587,000 cents exceeds SQLite INTEGER.
    # It must return a clear business error before any write/float conversion,
    # not raise OverflowError from save_quote.
    q57 = _quote(env, root_id, text57)
    assert q57.status_code == 400, q57.text
    detail57 = q57.json()["detail"]
    assert "integer-cent range" in detail57 and "OverflowError" not in q57.text
    assert count_rows("SELECT COUNT(*) FROM news_mutation_quotes") == before_state["quotes"] + 1
    assert count_rows("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == before_state["versions"]
    assert count_rows("SELECT COUNT(*) FROM news_mutation_progress") == before_state["progress"]
    assert cash("user:alice") == before_cash

    # Direct commit (no quote) at 57 also returns the same business error.
    direct57 = _commit(env, root_id, text57)
    assert direct57.status_code == 400, direct57.text
    assert "integer-cent range" in direct57.json()["detail"]
    assert _mutation_snapshot_state() == {
        "versions": before_state["versions"],
        "quotes": before_state["quotes"] + 1,
        "progress": before_state["progress"],
    }
    assert cash("user:alice") == before_cash

    # Committing the storable 56 quote: the charge guard refuses precision
    # loss BEFORE consuming the quote / charging / writing version/progress.
    c56 = _commit(env, root_id, text56, quote_id=quote56_id)
    assert c56.status_code == 400, c56.text
    assert "ledger precision" in c56.json()["detail"], c56.text
    assert mut_db.get_quote(quote56_id)["consumed_at"] is None
    assert cash("user:alice") == before_cash
    assert count_rows("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == before_state["versions"]
    assert count_rows("SELECT COUNT(*) FROM news_mutation_progress") == before_state["progress"]
    assert count_rows("SELECT COUNT(*) FROM ledger_entries") == 0


def test_old_rate_chargeable_boundary_46_47_and_no_side_effects(mutation_env, monkeypatch):
    env = mutation_env
    set_pricing(monkeypatch, **OLD)
    svc = env.service()
    _, root_id = create_root_news(svc, owner="user:alice", text=ROOT_BASE, deliver_to=["user:alice"])
    parent_text = str(news_db.get_variant(root_id)["text"])
    assert edit_distance(parent_text, _edit_for_units(46), max_units=4096) == 46

    q46 = _quote(env, root_id, _edit_for_units(46))
    assert q46.status_code == 200, q46.text
    assert q46.json()["cost_cents"] == 7036874417766300
    assert q46.json()["cost_cents"] <= MAX_CHARGEABLE_COST_CENTS
    assert q46.json()["chargeable"] is True

    q47 = _quote(env, root_id, _edit_for_units(47))
    assert q47.status_code == 200, q47.text
    b47 = q47.json()
    assert b47["cost_cents"] == 14073748835532700
    assert b47["chargeable"] is False

    before = _mutation_snapshot_state()
    before_cash = cash("user:alice")
    c47 = _commit(env, root_id, _edit_for_units(47), quote_id=b47["quote_id"])
    assert c47.status_code == 400, c47.text
    assert "ledger precision" in c47.json()["detail"], c47.text
    assert mut_db.get_quote(b47["quote_id"])["consumed_at"] is None
    assert cash("user:alice") == before_cash
    assert count_rows("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == before["versions"]
    assert count_rows("SELECT COUNT(*) FROM news_mutation_progress") == before["progress"]
    assert count_rows("SELECT COUNT(*) FROM ledger_entries") == 0


def test_old_rate_inspection_57_56_47_46_boundaries_and_budget_no_side_effects(
    mutation_env, monkeypatch
):
    env = mutation_env
    set_pricing(monkeypatch, **OLD)
    monkeypatch.setenv("IF_NEWS_PATCH_MAX_WINDOW_UNITS", "64")
    parent_text = "a" * 57 + "Z" * 8
    child_text = "b" * 57 + "Z" * 8
    svc, card_id, _root, child_id = _create_inspection_chain(
        env, parent_text=parent_text, child_text=child_text
    )
    assert edit_distance(parent_text, child_text, max_units=4096) == 57
    before = {
        "quotes": count_rows("SELECT COUNT(*) FROM news_mutation_quotes"),
        "inspections": count_rows("SELECT COUNT(*) FROM news_patch_inspections"),
        "versions": count_rows("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL"),
    }
    bob_before = cash("user:bob")

    # 57-unit window: cumulative 1.44e19 cents > SQLite INTEGER -> clean
    # business error at quote and at direct commit; nothing stored.
    q57 = _inspect_quote(env, child_id, start=0, length=57)
    assert q57.status_code == 400, q57.text
    assert "integer-cent range" in q57.json()["detail"]
    assert "OverflowError" not in q57.text
    d57 = _inspect_commit(env, child_id, start=0, length=57)
    assert d57.status_code == 400, d57.text
    assert "integer-cent range" in d57.json()["detail"]
    assert cash("user:bob") == bob_before
    assert count_rows("SELECT COUNT(*) FROM news_mutation_quotes") == before["quotes"]
    assert count_rows("SELECT COUNT(*) FROM news_patch_inspections") == before["inspections"]

    # 56-unit window: storable quote, non-chargeable; commit precision guard.
    q56 = _inspect_quote(env, child_id, start=0, length=56)
    assert q56.status_code == 200, q56.text
    b56 = q56.json()
    assert b56["edit_units"] == 56 and b56["cost_cents"] == 7205759403792793500
    assert b56["chargeable"] is False
    c56 = _inspect_commit(env, child_id, start=0, length=56, quote_id=b56["quote_id"])
    assert c56.status_code == 400, c56.text
    assert "ledger precision" in c56.json()["detail"]
    assert mut_db.get_quote(b56["quote_id"])["consumed_at"] is None
    assert cash("user:bob") == bob_before
    assert count_rows("SELECT COUNT(*) FROM news_patch_inspections") == before["inspections"]
    assert count_rows("SELECT COUNT(*) FROM news_patch_coverage") == 0
    assert mut_db.get_progress("user:bob", card_id, "INSPECT") == 0

    # Chargeable boundary 46 vs non-chargeable 47.
    q46 = _inspect_quote(env, child_id, start=0, length=46)
    assert q46.status_code == 200 and q46.json()["chargeable"] is True
    assert q46.json()["cost_cents"] == 7036874417766300
    q47 = _inspect_quote(env, child_id, start=0, length=47)
    assert q47.status_code == 200 and q47.json()["chargeable"] is False
    assert q47.json()["cost_cents"] == 14073748835532700
    c47 = _inspect_commit(env, child_id, start=0, length=47, quote_id=q47.json()["quote_id"])
    assert c47.status_code == 400 and "ledger precision" in c47.json()["detail"]
    assert cash("user:bob") == bob_before
    assert count_rows("SELECT COUNT(*) FROM news_patch_inspections") == before["inspections"]

    # Budget failure on a new paid inspection: no charge, no coverage, no
    # inspection row, quote remains unconsumed; retry with valid budget works.
    q2 = _inspect_quote(env, child_id, start=0, length=2)
    assert q2.status_code == 200, q2.text
    q2b = q2.json()
    assert q2b["cost_cents"] == 300 and q2b["chargeable"] is True
    failed_budget = _inspect_commit(
        env, child_id, start=0, length=2, quote_id=q2b["quote_id"], max_spend=0.01
    )
    assert failed_budget.status_code == 400, failed_budget.text
    assert "budget below server quote" in failed_budget.json()["detail"]
    assert mut_db.get_quote(q2b["quote_id"])["consumed_at"] is None
    assert cash("user:bob") == bob_before
    assert count_rows("SELECT COUNT(*) FROM news_patch_inspections") == before["inspections"]
    assert count_rows("SELECT COUNT(*) FROM news_patch_coverage") == 0
    assert mut_db.get_progress("user:bob", card_id, "INSPECT") == 0
    retry = _inspect_commit(
        env, child_id, start=0, length=2, quote_id=q2b["quote_id"], max_spend=10.0
    )
    assert retry.status_code == 200, retry.text
    assert retry.json()["cost_cents"] == 300
    assert bob_before - cash("user:bob") == pytest.approx(3.0)
    assert count_rows("SELECT COUNT(*) FROM news_patch_inspections") == before["inspections"] + 1
    assert mut_db.get_progress("user:bob", card_id, "INSPECT") == 2


# ---------------------------------------------------------------------------
# 4-5. New defaults 69/80/100 through real mutation and inspection paths
# ---------------------------------------------------------------------------


def test_new_default_mutation_69_80_100_real_quotes_and_commits(mutation_env, monkeypatch):
    env = mutation_env
    use_code_default_pricing(monkeypatch)
    svc = env.service()
    before_cash = cash("user:alice")
    for units in (69, 80, 100):
        _, root_id = create_root_news(svc, owner="user:alice", text=ROOT_BASE, deliver_to=["user:alice"])
        parent_text = str(news_db.get_variant(root_id)["text"])
        child_text = _edit_for_units(units)
        assert edit_distance(parent_text, child_text, max_units=4096) == units
        q = _quote(env, root_id, child_text)
        assert q.status_code == 200, q.text
        qb = q.json()
        expected_cents = MUTATION_TABLE_CENTS[units]
        assert qb["edit_units"] == units
        assert qb["units_before"] == 0 and qb["units_after"] == units
        assert qb["cost_cents"] == expected_cents
        assert qb["cost_cash"] == pytest.approx(expected_cents / 100.0)
        assert qb["chargeable"] is True
        assert qb["pricing"]["version"] == "cumulative-cents-v3"

        committed = _commit(env, root_id, child_text, quote_id=qb["quote_id"])
        assert committed.status_code == 200, committed.text
        cb = committed.json()
        assert cb["edit_units"] == units
        assert cb["text_edit_units"] == units and cb["claim_edit_units"] == 0
        assert cb["cost_cents"] == expected_cents
        assert cb["cost_cash"] == pytest.approx(expected_cents / 100.0)
        meta = mut_db.get_version_meta(cb["new_variant_id"])
        assert meta["edit_units"] == units and meta["cost_cents"] == expected_cents
        assert meta["pricing"]["version"] == "cumulative-cents-v3"
        assert meta["pricing"]["first_char_cash"] == 0.10
        progress = mut_db.get_progress("user:alice", qb["source_id"], "MUTATE")
        assert progress == units
    expected_total = (MUTATION_TABLE_CENTS[69] + MUTATION_TABLE_CENTS[80] + MUTATION_TABLE_CENTS[100]) / 100.0
    assert before_cash - cash("user:alice") == pytest.approx(expected_total)

    # Sequential cumulative (one source): 69, then +11 = 80, then +20 = 100.
    _, root_id = create_root_news(svc, owner="user:alice", text=ROOT_BASE, deliver_to=["user:alice"])
    current = ROOT_BASE
    spent = 0.0
    for target, add in ((69, 69), (80, 11), (100, 20)):
        start = cash("user:alice")
        new_text = current + "x" * add
        assert edit_distance(current, new_text, max_units=4096) == add
        q = _quote(env, root_id, new_text)
        assert q.status_code == 200, q.text
        qb = q.json()
        assert qb["units_before"] == target - add and qb["units_after"] == target
        previous_total = MUTATION_TABLE_CENTS[target - add] if target - add else 0
        expected_cents = MUTATION_TABLE_CENTS[target] - previous_total
        assert qb["cost_cents"] == expected_cents
        committed = _commit(env, root_id, new_text, quote_id=qb["quote_id"])
        assert committed.status_code == 200, committed.text
        assert start - cash("user:alice") == pytest.approx(expected_cents / 100.0)
        spent += expected_cents / 100.0
        root_id = committed.json()["new_variant_id"]
        current = new_text
    assert spent == pytest.approx(MUTATION_TABLE_CENTS[100] / 100.0)
    assert mut_db.get_progress("user:alice", qb["source_id"], "MUTATE") == 100


def test_new_default_inspection_69_80_100_windows_real_quotes_and_commits(mutation_env, monkeypatch):
    env = mutation_env
    use_code_default_pricing(monkeypatch)
    monkeypatch.setenv("IF_NEWS_PATCH_MAX_WINDOW_UNITS", "128")
    parent_text = "Z" * 108
    child_text = "a" * 100 + "Z" * 8
    svc, card_id, _root_id, child_id = _create_inspection_chain(
        env, parent_text=parent_text, child_text=child_text
    )
    assert edit_distance(parent_text, child_text, max_units=4096) == 100
    bob_before = cash("user:bob")

    # Cumulative windows 69 -> 80 -> 100: only newly covered paid positions
    # are charged, matching the inspection table.
    expected_steps = [
        (69, 69, 0, INSPECTION_TABLE_CENTS[69]),
        (80, 80, 69, INSPECTION_TABLE_CENTS[80] - INSPECTION_TABLE_CENTS[69]),
        (100, 100, 80, INSPECTION_TABLE_CENTS[100] - INSPECTION_TABLE_CENTS[80]),
    ]
    for length, expect_after, expect_before, expected_cents in expected_steps:
        q = _inspect_quote(env, child_id, start=0, length=length)
        assert q.status_code == 200, q.text
        qb = q.json()
        assert qb["edit_units"] == expect_after - expect_before
        assert qb["units_before"] == expect_before and qb["units_after"] == expect_after
        assert qb["cost_cents"] == expected_cents
        assert qb["cost_cash"] == pytest.approx(expected_cents / 100.0)
        assert qb["chargeable"] is True
        assert qb["pricing"]["version"] == "cumulative-cents-v3"
        assert qb["pricing"]["first_char_cash"] == 0.05
        assert qb["pricing"]["growth_ratio"] == 1.08
        committed = _inspect_commit(env, child_id, start=0, length=length, quote_id=qb["quote_id"])
        assert committed.status_code == 200, committed.text
        cb = committed.json()
        assert cb["units_charged"] == expect_after - expect_before
        assert cb["units_after"] == expect_after
        assert cb["cost_cents"] == expected_cents
        assert cb["cost_cash"] == pytest.approx(expected_cents / 100.0)
        assert cb["claim_change"]["hidden"] is True
    assert bob_before - cash("user:bob") == pytest.approx(INSPECTION_TABLE_CENTS[100] / 100.0)
    assert mut_db.get_progress("user:bob", card_id, "INSPECT") == 100


# ---------------------------------------------------------------------------
# 6. New-default chargeable boundary 337/338 and extreme 4096/8192
# ---------------------------------------------------------------------------


def test_new_default_chargeable_boundary_337_338_and_extremes_4096_8192(mutation_env, monkeypatch):
    env = mutation_env
    use_code_default_pricing(monkeypatch)
    svc = env.service()
    _, root_id = create_root_news(svc, owner="user:alice", text=ROOT_BASE, deliver_to=["user:alice"])
    parent_text = str(news_db.get_variant(root_id)["text"])
    assert edit_distance(parent_text, _edit_for_units(337), max_units=4096) == 337
    assert edit_distance(parent_text, _edit_for_units(338), max_units=4096) == 338

    q337 = _quote(env, root_id, _edit_for_units(337))
    assert q337.status_code == 200, q337.text
    b337 = q337.json()
    assert b337["cost_cents"] == 8898870736379880
    assert b337["cost_cents"] <= MAX_CHARGEABLE_COST_CENTS
    assert b337["chargeable"] is True

    q338 = _quote(env, root_id, _edit_for_units(338))
    assert q338.status_code == 200, q338.text
    b338 = q338.json()
    assert b338["cost_cents"] == 9788757810017878
    assert b338["cost_cents"] > MAX_CHARGEABLE_COST_CENTS
    assert b338["chargeable"] is False

    # 338 is non-chargeable: commit refuses before consuming/charging/writing.
    before = _mutation_snapshot_state()
    before_cash = cash("user:alice")
    c338 = _commit(env, root_id, _edit_for_units(338), quote_id=b338["quote_id"])
    assert c338.status_code == 400, c338.text
    assert "ledger precision" in c338.json()["detail"], c338.text
    assert mut_db.get_quote(b338["quote_id"])["consumed_at"] is None
    assert cash("user:alice") == before_cash
    assert count_rows("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == before["versions"]
    assert count_rows("SELECT COUNT(*) FROM news_mutation_progress") == before["progress"]

    # 337 chargeable boundary: with funded account it commits at exact cents.
    create_account("user:rich", owner_type="user", initial_cash=10**15)
    news_db.create_user("user:rich")
    svc = env.service()
    card_id, root_rich = create_root_news(svc, owner="user:alice", text=ROOT_BASE, deliver_to=["user:alice"])
    deliver(svc, root_rich, "user:rich", sender="user:alice")
    ms = NewsMutationService(svc)
    rich_before = cash("user:rich")
    q = ms.quote_mutation(parent_variant_id=root_rich, editor_id="user:rich", new_text=_edit_for_units(337))
    assert q["edit_units"] == 337 and q["cost_cents"] == 8898870736379880
    assert q["chargeable"] is True
    outcome = ms.commit_mutation(editor_id="user:rich", new_text=_edit_for_units(337), quote_id=q["quote_id"])
    assert outcome.edit_units == 337 and outcome.cost_cents == 8898870736379880
    assert outcome.cost_cash == pytest.approx(88988707363798.8)
    assert rich_before - cash("user:rich") == pytest.approx(88988707363798.8, rel=1e-10)
    assert mut_db.get_progress("user:rich", card_id, "MUTATE") == 337
    assert mut_db.get_version_meta(outcome.new_variant_id)["cost_cents"] == 8898870736379880

    # Extremes at actual defaults: 4096 (default max_units) and 8192 (with
    # max_units/max_total raised) both refuse with the range business error
    # quickly, never attempting huge exponentiation or writes.
    _, root_4096 = create_root_news(svc, owner="user:alice", text="x", deliver_to=["user:alice"])
    assert edit_distance("x", "y" * 4096, max_units=4096) == 4096
    before_4096 = _mutation_snapshot_state()
    resp4096 = _quote(env, root_4096, "y" * 4096)
    assert resp4096.status_code == 400, resp4096.text
    assert "integer-cent range" in resp4096.json()["detail"]
    assert _mutation_snapshot_state() == before_4096

    monkeypatch.setenv("IF_NEWS_MUTATION_MAX_UNITS", "8192")
    monkeypatch.setenv("IF_NEWS_MUTATION_MAX_TOTAL_UNITS", "8192")
    _, root_8192 = create_root_news(svc, owner="user:alice", text="x", deliver_to=["user:alice"])
    assert edit_distance("x", "y" * 8192, max_units=8192) == 8192
    before_8192 = _mutation_snapshot_state()
    resp8192 = _quote(env, root_8192, "y" * 8192)
    assert resp8192.status_code == 400, resp8192.text
    assert "integer-cent range" in resp8192.json()["detail"]
    direct8192 = _commit(env, root_8192, "y" * 8192)
    assert direct8192.status_code == 400
    assert "integer-cent range" in direct8192.json()["detail"]
    assert _mutation_snapshot_state() == before_8192


# ---------------------------------------------------------------------------
# 6b. Per-operation and cumulative unit limits at actual defaults
# ---------------------------------------------------------------------------


def test_cumulative_and_per_operation_unit_limits_at_new_defaults(mutation_env, monkeypatch):
    env = mutation_env
    use_code_default_pricing(monkeypatch)
    set_pricing(monkeypatch, max_units="10", max_total="4")
    svc = env.service()
    _, root_id = create_root_news(svc, owner="user:alice", text=ROOT_BASE, deliver_to=["user:alice"])
    before_cash = cash("user:alice")
    q3 = _quote(env, root_id, ROOT_BASE + "xxx")
    assert q3.status_code == 200, q3.text
    assert q3.json()["edit_units"] == 3
    assert q3.json()["cost_cents"] == 33  # F_new(3) = round(33.1)
    c3 = _commit(env, root_id, ROOT_BASE + "xxx", quote_id=q3.json()["quote_id"])
    assert c3.status_code == 200, c3.text
    assert before_cash - cash("user:alice") == pytest.approx(0.33)
    assert mut_db.get_progress("user:alice", q3.json()["source_id"], "MUTATE") == 3

    before_state = _mutation_snapshot_state()
    cash_before = cash("user:alice")
    # 3 stored + 2 new = 5 > max_total 4: refused before pricing/write.
    over_total = _quote(env, root_id, ROOT_BASE + "xxxxx")
    assert over_total.status_code == 400, over_total.text
    assert over_total.json()["detail"] == "cumulative edit limit reached for this file"
    over_commit = _commit(env, root_id, ROOT_BASE + "xxxxx")
    assert over_commit.status_code == 400
    assert over_commit.json()["detail"] == "cumulative edit limit reached for this file"
    assert _mutation_snapshot_state() == before_state
    assert cash("user:alice") == cash_before

    # Exactly to the limit: 3 -> 4 units, F_new(4)-F_new(3) = 46-33 = 13 cents.
    q4 = _quote(env, root_id, ROOT_BASE + "y")
    assert q4.status_code == 200, q4.text
    assert q4.json()["units_before"] == 3 and q4.json()["units_after"] == 4
    assert q4.json()["cost_cents"] == 13
    c4 = _commit(env, root_id, ROOT_BASE + "y", quote_id=q4.json()["quote_id"])
    assert c4.status_code == 200, c4.text
    assert cash_before - cash("user:alice") == pytest.approx(0.13)

    # Per-operation max_units=10: an 11-unit edit is EDIT_TOO_LARGE before any
    # pricing/DB work, even though cumulative headroom is irrelevant.
    before_state = _mutation_snapshot_state()
    cash_before = cash("user:alice")
    too_large = _quote(env, root_id, ROOT_BASE + "z" * 11)
    assert too_large.status_code == 400, too_large.text
    assert too_large.json()["detail"] == "edit exceeds maximum units"
    assert _mutation_snapshot_state() == before_state
    assert cash("user:alice") == cash_before


# ---------------------------------------------------------------------------
# 7. Invalid/extreme configuration and budget validation
# ---------------------------------------------------------------------------


def test_invalid_and_extreme_configuration_bounds(mutation_env, monkeypatch):
    env = mutation_env
    base = {
        "IF_NEWS_MUTATION_FIRST_CHAR_CASH": "1.0",
        "IF_NEWS_MUTATION_GROWTH_RATIO": "2.0",
        "IF_NEWS_INSPECTION_FIRST_CHAR_CASH": "1.0",
        "IF_NEWS_INSPECTION_GROWTH_RATIO": "2.0",
        "IF_NEWS_MUTATION_QUOTE_TTL_SECONDS": "120",
        "IF_NEWS_MUTATION_MAX_UNITS": None,
        "IF_NEWS_MUTATION_MAX_TOTAL_UNITS": None,
        "IF_NEWS_MUTATION_MAX_TEXT_UNITS": None,
        "IF_NEWS_PATCH_MAX_WINDOW_UNITS": None,
    }

    def _reset() -> None:
        for key, value in base.items():
            if value is None:
                monkeypatch.delenv(key, raising=False)
            else:
                monkeypatch.setenv(key, value)

    mutation_invalid = [
        ("IF_NEWS_MUTATION_FIRST_CHAR_CASH", "-0.01"),
        ("IF_NEWS_MUTATION_FIRST_CHAR_CASH", "abc"),
        ("IF_NEWS_MUTATION_FIRST_CHAR_CASH", "NaN"),
        ("IF_NEWS_MUTATION_FIRST_CHAR_CASH", "inf"),
        ("IF_NEWS_MUTATION_FIRST_CHAR_CASH", "1e20"),
        ("IF_NEWS_MUTATION_GROWTH_RATIO", "0.99"),
        ("IF_NEWS_MUTATION_GROWTH_RATIO", "NaN"),
        ("IF_NEWS_MUTATION_GROWTH_RATIO", "inf"),
        ("IF_NEWS_MUTATION_GROWTH_RATIO", "1001"),
        ("IF_NEWS_MUTATION_GROWTH_RATIO", "1e400"),
        ("IF_NEWS_MUTATION_QUOTE_TTL_SECONDS", "0"),
        ("IF_NEWS_MUTATION_QUOTE_TTL_SECONDS", "-5"),
        ("IF_NEWS_MUTATION_QUOTE_TTL_SECONDS", "inf"),
        ("IF_NEWS_MUTATION_QUOTE_TTL_SECONDS", "1e12"),
        ("IF_NEWS_MUTATION_MAX_UNITS", "0"),
        ("IF_NEWS_MUTATION_MAX_UNITS", "1000001"),
        ("IF_NEWS_MUTATION_MAX_UNITS", "abc"),
        ("IF_NEWS_MUTATION_MAX_TOTAL_UNITS", "0"),
    ]
    inspection_invalid = [
        ("IF_NEWS_INSPECTION_FIRST_CHAR_CASH", "inf"),
        ("IF_NEWS_INSPECTION_FIRST_CHAR_CASH", "1e20"),
        ("IF_NEWS_INSPECTION_GROWTH_RATIO", "1001"),
        ("IF_NEWS_INSPECTION_GROWTH_RATIO", "NaN"),
    ]
    window_invalid = [
        ("IF_NEWS_PATCH_MAX_WINDOW_UNITS", "0"),
        ("IF_NEWS_PATCH_MAX_WINDOW_UNITS", "1000001"),
        ("IF_NEWS_PATCH_MAX_WINDOW_UNITS", "abc"),
    ]
    _reset()
    svc = env.service()
    _, root_id = create_root_news(svc, owner="user:alice", text=ROOT_BASE, deliver_to=["user:alice"])
    before = _mutation_snapshot_state()
    before_cash = cash("user:alice")
    for key, value in mutation_invalid:
        _reset()
        monkeypatch.setenv(key, value)
        with pytest.raises(NewsMutationError) as exc:
            _pricing_for("MUTATE")
        assert exc.value.status_code == 500 and exc.value.code == "PRICING_CONFIG_INVALID", (key, value)
        resp = _quote(env, root_id, _edit_for_units(1))
        assert resp.status_code == 500, (key, value, resp.text)
        assert "invalid" in resp.json()["detail"].lower()
        assert _mutation_snapshot_state() == before
        assert cash("user:alice") == before_cash
    for key, value in inspection_invalid:
        _reset()
        monkeypatch.setenv(key, value)
        with pytest.raises(NewsMutationError) as exc:
            _pricing_for("INSPECT")
        assert exc.value.status_code == 500 and exc.value.code == "PRICING_CONFIG_INVALID", (key, value)
    for key, value in window_invalid:
        _reset()
        monkeypatch.setenv(key, value)
        with pytest.raises(NewsMutationError) as exc:
            _max_window_units()
        assert exc.value.status_code == 500 and exc.value.code == "PRICING_CONFIG_INVALID", (key, value)
    _reset()

    # Extreme legal configuration: ratio=1000 is accepted, quick bound refusal
    # for a long edit; linear r=1 allows 8192 units; p=0 is free but bounded.
    _reset()
    monkeypatch.setenv("IF_NEWS_MUTATION_FIRST_CHAR_CASH", "0.10")
    monkeypatch.setenv("IF_NEWS_MUTATION_GROWTH_RATIO", "1000")
    extreme = _pricing_for("MUTATE")
    assert extreme.first_char_cents == 10 and float(extreme.growth_ratio) == pytest.approx(1000.0)
    assert extreme.cumulative_cents(1) == 10
    svc = env.service()
    _, root_ext = create_root_news(svc, owner="user:alice", text=ROOT_BASE, deliver_to=["user:alice"])
    q1 = _quote(env, root_ext, _edit_for_units(1))
    assert q1.status_code == 200, q1.text
    assert q1.json()["cost_cents"] == 10 and q1.json()["chargeable"] is True
    q_long = _quote(env, root_ext, _edit_for_units(100))
    assert q_long.status_code == 400 and "integer-cent range" in q_long.json()["detail"]

    # Linear r=1 with first=0.01: 8192 units = 81.92 cash (8192 cents), fits
    # both bounds and commits through the real service.
    _reset()
    monkeypatch.setenv("IF_NEWS_MUTATION_FIRST_CHAR_CASH", "0.01")
    monkeypatch.setenv("IF_NEWS_MUTATION_GROWTH_RATIO", "1.0")
    monkeypatch.setenv("IF_NEWS_MUTATION_MAX_UNITS", "8192")
    monkeypatch.setenv("IF_NEWS_MUTATION_MAX_TOTAL_UNITS", "8192")
    linear = _pricing_for("MUTATE")
    assert linear.cumulative_cents(8192) == 8192
    _, root_lin = create_root_news(svc, owner="user:alice", text="x", deliver_to=["user:alice"])
    assert edit_distance("x", "y" * 8192, max_units=8192) == 8192
    before_cash = cash("user:alice")
    qlin = _quote(env, root_lin, "y" * 8192)
    assert qlin.status_code == 200, qlin.text
    assert qlin.json()["cost_cents"] == 8192 and qlin.json()["chargeable"] is True
    clin = _commit(env, root_lin, "y" * 8192, quote_id=qlin.json()["quote_id"], max_spend=100000.0)
    assert clin.status_code == 200, clin.text
    assert clin.json()["cost_cents"] == 8192
    assert before_cash - cash("user:alice") == pytest.approx(81.92)
    assert mut_db.get_progress("user:alice", qlin.json()["source_id"], "MUTATE") == 8192

    # p=0 free schedule: 8192 units cost 0 and remain allowed/chargeable.
    _reset()
    monkeypatch.setenv("IF_NEWS_MUTATION_FIRST_CHAR_CASH", "0.0")
    monkeypatch.setenv("IF_NEWS_MUTATION_GROWTH_RATIO", "1.10")
    monkeypatch.setenv("IF_NEWS_MUTATION_MAX_UNITS", "8192")
    monkeypatch.setenv("IF_NEWS_MUTATION_MAX_TOTAL_UNITS", "8192")
    _, root_free = create_root_news(svc, owner="user:alice", text="x", deliver_to=["user:alice"])
    qfree = _quote(env, root_free, "y" * 8192)
    assert qfree.status_code == 200, qfree.text
    assert qfree.json()["cost_cents"] == 0 and qfree.json()["chargeable"] is True
    cfree = _commit(env, root_free, "y" * 8192, quote_id=qfree.json()["quote_id"])
    assert cfree.status_code == 200, cfree.text
    assert cfree.json()["cost_cents"] == 0 and cfree.json()["cost_cash"] == 0.0
    assert mut_db.get_progress("user:alice", qfree.json()["source_id"], "MUTATE") == 8192

    # Invalid budgets (negative / non-finite / absurd) are business errors with
    # no side effects; a failed commit can be retried with a valid budget.
    _reset()
    use_code_default_pricing(monkeypatch)
    _, root_budget = create_root_news(svc, owner="user:alice", text=ROOT_BASE, deliver_to=["user:alice"])
    text2 = _edit_for_units(2)
    qb = _quote(env, root_budget, text2)
    assert qb.status_code == 200 and qb.json()["cost_cents"] == 21
    qid = qb.json()["quote_id"]
    before = _mutation_snapshot_state()
    before_cash = cash("user:alice")
    for bad_budget in (-1.0, "not-a-number", 1e20):
        c = _commit(env, root_budget, text2, quote_id=qid, max_spend=bad_budget)
        assert c.status_code in (400, 422), (bad_budget, c.status_code, c.text)
    ms_budget = NewsMutationService(svc)
    for bad_budget in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(NewsMutationError) as exc:
            ms_budget.commit_mutation(
                editor_id="user:alice", new_text=text2, quote_id=qid, max_spend_cash=bad_budget
            )
        assert exc.value.code == "INVALID_BUDGET"
    assert _mutation_snapshot_state() == before
    assert cash("user:alice") == before_cash
    assert mut_db.get_quote(qid)["consumed_at"] is None
    # Retry the same valid quote with a sane budget succeeds exactly once.
    ok = _commit(env, root_budget, text2, quote_id=qid, max_spend=1.0)
    assert ok.status_code == 200, ok.text
    assert ok.json()["cost_cents"] == 21
    assert before_cash - cash("user:alice") == pytest.approx(0.21)


# ---------------------------------------------------------------------------
# 8. Quote binds pricing snapshot; config change rejects stale quotes
# ---------------------------------------------------------------------------


def test_stale_quote_on_pricing_config_change_mutation_and_inspection(mutation_env, monkeypatch):
    env = mutation_env
    use_code_default_pricing(monkeypatch)
    svc = env.service()

    # --- mutation: change a rate that alters the price -------------------
    _, root_id = create_root_news(svc, owner="user:alice", text=ROOT_BASE, deliver_to=["user:alice"])
    text2 = _edit_for_units(2)
    q = _quote(env, root_id, text2)
    assert q.status_code == 200 and q.json()["cost_cents"] == 21
    qid = q.json()["quote_id"]
    before = _mutation_snapshot_state()
    before_cash = cash("user:alice")
    set_pricing(monkeypatch, p="1.0", r="2.0")  # only mutation changes
    stale = _commit(env, root_id, text2, quote_id=qid)
    assert stale.status_code == 409, stale.text
    assert "pricing configuration changed" in stale.json()["detail"]
    assert "re-quote" in stale.json()["detail"]
    assert mut_db.get_quote(qid)["consumed_at"] is None
    assert cash("user:alice") == before_cash
    assert _mutation_snapshot_state() == before
    # Re-quote under the current snapshot commits at the current price.
    q2 = _quote(env, root_id, text2)
    assert q2.status_code == 200 and q2.json()["cost_cents"] == 300
    ok = _commit(env, root_id, text2, quote_id=q2.json()["quote_id"])
    assert ok.status_code == 200, ok.text
    assert ok.json()["cost_cents"] == 300
    assert before_cash - cash("user:alice") == pytest.approx(3.0)

    # --- snapshot also covers non-rate limits: same price, changed max_units
    _, root_lim = create_root_news(svc, owner="user:alice", text=ROOT_BASE, deliver_to=["user:alice"])
    ql = _quote(env, root_lim, text2)
    assert ql.status_code == 200 and ql.json()["cost_cents"] == 300
    qlid = ql.json()["quote_id"]
    monkeypatch.setenv("IF_NEWS_MUTATION_MAX_UNITS", "5000")
    before = _mutation_snapshot_state()
    before_cash = cash("user:alice")
    stale_limit = _commit(env, root_lim, text2, quote_id=qlid)
    assert stale_limit.status_code == 409, stale_limit.text
    assert "pricing configuration changed" in stale_limit.json()["detail"]
    assert mut_db.get_quote(qlid)["consumed_at"] is None
    assert _mutation_snapshot_state() == before
    assert cash("user:alice") == before_cash
    monkeypatch.delenv("IF_NEWS_MUTATION_MAX_UNITS", raising=False)

    # --- inspection: inspection rate change invalidates inspection quote --
    use_code_default_pricing(monkeypatch)
    monkeypatch.setenv("IF_NEWS_PATCH_MAX_WINDOW_UNITS", "32")
    parent_text = "a" * 20 + "Z" * 4
    child_text = "b" * 20 + "Z" * 4
    _svc, card, _root, child_id = _create_inspection_chain(
        env, parent_text=parent_text, child_text=child_text
    )
    iq = _inspect_quote(env, child_id, start=0, length=2)
    assert iq.status_code == 200, iq.text
    iqb = iq.json()
    assert iqb["cost_cents"] == 10  # F_inspect(2) = 10 cents at 0.05/1.08
    assert iqb["chargeable"] is True
    iqid = iqb["quote_id"]
    bob_before = cash("user:bob")
    set_pricing(monkeypatch, inspect_p="0.10", inspect_r="1.08")
    stale_i = _inspect_commit(env, child_id, start=0, length=2, quote_id=iqid)
    assert stale_i.status_code == 409, stale_i.text
    assert "pricing configuration changed" in stale_i.json()["detail"]
    assert mut_db.get_quote(iqid)["consumed_at"] is None
    assert cash("user:bob") == bob_before
    assert count_rows("SELECT COUNT(*) FROM news_patch_inspections") == 0
    assert mut_db.get_progress("user:bob", card, "INSPECT") == 0
    # Re-quote under the new inspection snapshot succeeds.
    iq2 = _inspect_quote(env, child_id, start=0, length=2)
    assert iq2.status_code == 200
    assert iq2.json()["cost_cents"] == 21  # 0.10 first unit x2 at 1.08
    ci = _inspect_commit(env, child_id, start=0, length=2, quote_id=iq2.json()["quote_id"])
    assert ci.status_code == 200, ci.text
    assert ci.json()["cost_cents"] == 21
    assert bob_before - cash("user:bob") == pytest.approx(0.21)


# ---------------------------------------------------------------------------
# 9. Free comparison and purchased-inspection replay bypass cost bounds
# ---------------------------------------------------------------------------


def test_free_and_replay_inspection_bypass_bounds_and_remain_available(mutation_env, monkeypatch):
    env = mutation_env
    use_code_default_pricing(monkeypatch)
    parent_text = "a" * 20 + "Z" * 4
    child_text = "b" * 20 + "Z" * 4
    svc, card, _root, child_id = _create_inspection_chain(
        env, parent_text=parent_text, child_text=child_text
    )
    bob_before = cash("user:bob")
    q = _inspect_quote(env, child_id, start=0, length=2)
    assert q.status_code == 200 and q.json()["cost_cents"] == 10
    paid = _inspect_commit(env, child_id, start=0, length=2, quote_id=q.json()["quote_id"])
    assert paid.status_code == 200, paid.text
    assert bob_before - cash("user:bob") == pytest.approx(0.10)
    assert mut_db.get_progress("user:bob", card, "INSPECT") == 2
    assert count_rows("SELECT COUNT(*) FROM news_patch_inspections") == 1

    # Extreme configuration (old high rates, huge first price, cumulative cap
    # below the already stored progress): a replay of the purchased window is
    # not a new charge and must stay available without charging or resetting.
    set_pricing(
        monkeypatch,
        inspect_p="1.0",
        inspect_r="2.0",
        max_total="1",
    )
    before_state = {
        "inspections": count_rows("SELECT COUNT(*) FROM news_patch_inspections"),
        "progress": mut_db.get_progress("user:bob", card, "INSPECT"),
    }
    cash_before = cash("user:bob")
    replay = _inspect_commit(env, child_id, start=0, length=2)
    assert replay.status_code == 200, replay.text
    rb = replay.json()
    assert rb["replayed"] is True and rb["free"] is False
    assert rb["cost_cents"] == 0 and rb["cost_cash"] == 0.0
    assert rb["claim_change"]["hidden"] is True
    assert cash("user:bob") == cash_before
    assert count_rows("SELECT COUNT(*) FROM news_patch_inspections") == before_state["inspections"]
    assert mut_db.get_progress("user:bob", card, "INSPECT") == before_state["progress"]

    # Quote for the same purchased window also returns a zero-cost same-window
    # quote (no bound rejection) and commits as a replay.
    rq = _inspect_quote(env, child_id, start=0, length=2)
    assert rq.status_code == 200, rq.text
    assert rq.json()["edit_units"] == 0 and rq.json()["cost_cents"] == 0
    assert rq.json()["replayed"] is True and rq.json()["chargeable"] is True
    rc = _inspect_commit(env, child_id, start=0, length=2, quote_id=rq.json()["quote_id"])
    assert rc.status_code == 200, rc.text
    assert rc.json()["replayed"] is True and rc.json()["cost_cents"] == 0
    assert cash("user:bob") == cash_before

    # A genuinely new paid window under the extreme config is refused cleanly
    # (CUMULATIVE_LIMIT because progress already exceeds max_total) with no
    # state changes; free direct comparison still works.
    new_quote = _inspect_quote(env, child_id, start=10, length=2)
    assert new_quote.status_code == 400, new_quote.text
    assert new_quote.json()["detail"] == "cumulative edit limit reached for this file"
    assert cash("user:bob") == cash_before
    assert count_rows("SELECT COUNT(*) FROM news_patch_inspections") == before_state["inspections"]

    # Free direct comparison: Bob can read both parent and child, so even at
    # absurd rates and max_total below stored progress, quote+commit succeed
    # with cost 0/free True and no writes to coverage/progress/cash.
    set_pricing(
        monkeypatch,
        inspect_p="1000",
        inspect_r="2.0",
        max_total="1",
    )
    _svc2, card2, root2, child2 = _create_inspection_chain(
        env,
        parent_text="c" * 20 + "Z" * 4,
        child_text="d" * 20 + "Z" * 4,
        deliver_root_to=("user:bob",),
    )
    bob_before_free = cash("user:bob")
    fq = _inspect_quote(env, child2, start=0, length=2)
    assert fq.status_code == 200, fq.text
    assert fq.json()["free"] is True and fq.json()["edit_units"] == 0
    assert fq.json()["cost_cents"] == 0 and fq.json()["cost_cash"] == 0.0
    fc = _inspect_commit(env, child2, start=0, length=2, quote_id=fq.json()["quote_id"])
    assert fc.status_code == 200, fc.text
    assert fc.json()["free"] is True and fc.json()["cost_cents"] == 0
    assert cash("user:bob") == bob_before_free
    assert count_rows("SELECT COUNT(*) FROM news_patch_inspections") == 1  # no paid row
    assert mut_db.get_progress("user:bob", card2, "INSPECT") == 0


# ---------------------------------------------------------------------------
# 10. Historical amounts/progress are never recomputed after a rate change
# ---------------------------------------------------------------------------


def test_historical_versions_and_progress_not_recomputed_after_rate_change(mutation_env, monkeypatch):
    env = mutation_env
    set_pricing(monkeypatch, **OLD)
    svc = env.service()
    _, root_id = create_root_news(svc, owner="user:alice", text="abcdef", deliver_to=["user:alice"])
    before_cash = cash("user:alice")

    q1 = _quote(env, root_id, "abXYef")
    assert q1.status_code == 200 and q1.json()["cost_cents"] == 300
    c1 = _commit(env, root_id, "abXYef", quote_id=q1.json()["quote_id"])
    assert c1.status_code == 200, c1.text
    v1 = c1.json()["new_variant_id"]
    meta1 = mut_db.get_version_meta(v1)
    assert meta1["cost_cents"] == 300 and meta1["edit_units"] == 2
    assert meta1["pricing"]["version"] == "cumulative-cents-v3"
    assert meta1["pricing"]["first_char_cash"] == 1.0
    assert mut_db.get_progress("user:alice", q1.json()["source_id"], "MUTATE") == 2
    assert before_cash - cash("user:alice") == pytest.approx(3.0)

    # Make an old-rate quote for the next edit, then switch to actual defaults.
    q_old_next = _quote(env, v1, "abXYefZZ")
    assert q_old_next.status_code == 200 and q_old_next.json()["cost_cents"] == 1200
    q_old_next_id = q_old_next.json()["quote_id"]
    source_id = q1.json()["source_id"]
    use_code_default_pricing(monkeypatch)

    # Stored v1 metadata, paid amount and progress are untouched by the config
    # change; the in-flight old quote is stale and rejected without side effects.
    assert mut_db.get_version_meta(v1) == meta1
    assert mut_db.get_progress("user:alice", source_id, "MUTATE") == 2
    assert before_cash - cash("user:alice") == pytest.approx(3.0)
    stale = _commit(env, v1, "abXYefZZ", quote_id=q_old_next_id)
    assert stale.status_code == 409 and "pricing configuration changed" in stale.json()["detail"]
    assert mut_db.get_quote(q_old_next_id)["consumed_at"] is None
    assert mut_db.get_version_meta(v1) == meta1
    assert count_rows("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == 2
    assert cash("user:alice") == pytest.approx(before_cash - 3.0)

    # New edits continue from stored units (2) under the current policy only:
    # 2 -> 4 units costs F_new(4)-F_new(2) = 46-21 = 25 cents.
    q2 = _quote(env, v1, "abXYefZZ")
    assert q2.status_code == 200, q2.text
    assert q2.json()["units_before"] == 2 and q2.json()["units_after"] == 4
    assert q2.json()["cost_cents"] == 25
    c2 = _commit(env, v1, "abXYefZZ", quote_id=q2.json()["quote_id"])
    assert c2.status_code == 200, c2.text
    assert c2.json()["cost_cents"] == 25
    v2 = c2.json()["new_variant_id"]
    meta2 = mut_db.get_version_meta(v2)
    assert meta2["cost_cents"] == 25
    assert meta2["pricing"]["first_char_cash"] == 0.10
    # The earlier version's paid record is still exactly the old amount.
    assert mut_db.get_version_meta(v1)["cost_cents"] == 300
    assert mut_db.get_version_meta(v1)["pricing"]["first_char_cash"] == 1.0
    assert mut_db.get_progress("user:alice", source_id, "MUTATE") == 4
    assert before_cash - cash("user:alice") == pytest.approx(3.25)
    # Ledger history keeps both actual charges (3.00 + 0.25).
    assert count_rows(
        "SELECT COUNT(*) FROM ledger_entries WHERE account_id = 'user:alice' AND asset_type = 'CASH'"
    ) == 2


# ---------------------------------------------------------------------------
# 11. Split, relay, reopen, room isolation at new defaults
# ---------------------------------------------------------------------------


def test_split_relay_reopen_and_room_change_at_new_defaults(mutation_env, monkeypatch):
    env = mutation_env
    use_code_default_pricing(monkeypatch)
    svc = env.service()

    # Same player split 30+39 on one source == one-shot 69 units.
    _, root_split = create_root_news(svc, owner="user:alice", text="base", deliver_to=["user:alice"])
    before = cash("user:alice")
    q_a = _quote(env, root_split, "base" + "x" * 30)
    assert q_a.status_code == 200 and q_a.json()["edit_units"] == 30
    assert q_a.json()["cost_cents"] == MUTATION_TABLE_CENTS[30]
    c_a = _commit(env, root_split, "base" + "x" * 30, quote_id=q_a.json()["quote_id"])
    assert c_a.status_code == 200
    mid_id = c_a.json()["new_variant_id"]
    q_b = _quote(env, mid_id, "base" + "x" * 30 + "y" * 39)
    assert q_b.status_code == 200 and q_b.json()["edit_units"] == 39
    assert q_b.json()["units_before"] == 30 and q_b.json()["units_after"] == 69
    assert q_b.json()["cost_cents"] == MUTATION_TABLE_CENTS[69] - MUTATION_TABLE_CENTS[30]
    c_b = _commit(env, mid_id, "base" + "x" * 30 + "y" * 39, quote_id=q_b.json()["quote_id"])
    assert c_b.status_code == 200
    assert before - cash("user:alice") == pytest.approx(MUTATION_TABLE_CENTS[69] / 100.0)

    _, root_oneshot = create_root_news(svc, owner="user:alice", text="base", deliver_to=["user:alice"])
    oneshot = _commit(env, root_oneshot, "base" + "z" * 69)
    assert oneshot.status_code == 200
    assert oneshot.json()["cost_cents"] == MUTATION_TABLE_CENTS[69]

    # 甲乙甲 relay: each player's own cumulative count and price.
    _, relay_root = create_root_news(svc, owner="user:alice", text="base", deliver_to=["user:alice"])
    a0 = cash("user:alice")
    b0 = cash("user:bob")
    ra = _commit(env, relay_root, "base" + "a" * 10)
    assert ra.status_code == 200 and ra.json()["cost_cents"] == MUTATION_TABLE_CENTS[10]
    child_a = ra.json()["new_variant_id"]
    deliver(svc, child_a, "user:bob", sender="user:alice")
    rb = _commit(env, child_a, "base" + "a" * 10 + "b" * 10, actor="user:bob")
    assert rb.status_code == 200 and rb.json()["cost_cents"] == MUTATION_TABLE_CENTS[10]
    child_b = rb.json()["new_variant_id"]
    deliver(svc, child_b, "user:alice", sender="user:bob")
    ra2 = _commit(env, child_b, "base" + "a" * 10 + "b" * 10 + "c" * 10, actor="user:alice")
    assert ra2.status_code == 200
    # Alice continues from 10 -> 20: F(20)-F(10) = 573-159 = 414 cents.
    assert ra2.json()["units_before"] == 10 and ra2.json()["units_after"] == 20
    assert ra2.json()["cost_cents"] == MUTATION_TABLE_CENTS[20] - MUTATION_TABLE_CENTS[10] == 414
    assert a0 - cash("user:alice") == pytest.approx(
        (MUTATION_TABLE_CENTS[10] + (MUTATION_TABLE_CENTS[20] - MUTATION_TABLE_CENTS[10])) / 100.0
    )
    assert b0 - cash("user:bob") == pytest.approx(MUTATION_TABLE_CENTS[10] / 100.0)
    assert mut_db.get_progress("user:alice", ra2.json()["source_id"], "MUTATE") == 20
    assert mut_db.get_progress("user:bob", ra2.json()["source_id"], "MUTATE") == 10

    # Reopen: closing the connection and using a fresh service instance keeps
    # stored progress and accepts a new quote/commit after restart.
    close_connection(env.room)
    svc_after = NewsService(SqliteEventStore())
    ms_after = NewsMutationService(svc_after)
    reopen_text = "base" + "a" * 10 + "b" * 10 + "c" * 10 + "d" * 10
    q_reopen = ms_after.quote_mutation(
        parent_variant_id=ra2.json()["new_variant_id"], editor_id="user:alice", new_text=reopen_text
    )
    assert q_reopen["units_before"] == 20 and q_reopen["units_after"] == 30
    assert q_reopen["cost_cents"] == MUTATION_TABLE_CENTS[30] - MUTATION_TABLE_CENTS[20]
    c_reopen = ms_after.commit_mutation(
        editor_id="user:alice", new_text=reopen_text, quote_id=q_reopen["quote_id"]
    )
    assert c_reopen.cost_cents == MUTATION_TABLE_CENTS[30] - MUTATION_TABLE_CENTS[20]
    assert mut_db.get_progress("user:alice", q_reopen["source_id"], "MUTATE") == 30

    # Another room: same player's cumulative count starts at zero (per-room
    # source files) and does not leak the first room's 30 units.
    room2 = f"nm-room2-{uuid4().hex[:10]}"
    token2 = room_id_var.set(room2)
    try:
        schema.init_schema()
        mut_db.ensure_schema()
        create_account("user:alice", owner_type="user", initial_cash=100_000.0)
        news_db.create_user("user:alice")
        _, root_r2 = create_root_news(svc_after, owner="user:alice", text="base", deliver_to=["user:alice"])
        ms2 = NewsMutationService(svc_after)
        q_r2 = ms2.quote_mutation(
            parent_variant_id=root_r2, editor_id="user:alice", new_text="base" + "e" * 10
        )
        assert q_r2["units_before"] == 0 and q_r2["units_after"] == 10
        assert q_r2["cost_cents"] == MUTATION_TABLE_CENTS[10]
        c_r2 = ms2.commit_mutation(
            editor_id="user:alice", new_text="base" + "e" * 10, quote_id=q_r2["quote_id"]
        )
        assert c_r2.cost_cents == MUTATION_TABLE_CENTS[10]
        assert mut_db.get_progress("user:alice", q_r2["source_id"], "MUTATE") == 10
    finally:
        close_connection(room2)
        room_id_var.reset(token2)
    # First room's progress is independent and unchanged.
    assert mut_db.get_progress("user:alice", q_reopen["source_id"], "MUTATE") == 30


# ---------------------------------------------------------------------------
# 12. Concurrent quotes/commits at actual defaults
# ---------------------------------------------------------------------------


def test_concurrent_mutation_commit_at_new_defaults_charges_once(mutation_env, monkeypatch):
    env = mutation_env
    use_code_default_pricing(monkeypatch)
    svc = env.service()
    _, root_id = create_root_news(svc, owner="user:alice", text=ROOT_BASE, deliver_to=["user:alice"])
    new_text = _edit_for_units(2)
    q_a = _quote(env, root_id, new_text)
    q_b = _quote(env, root_id, new_text)
    assert q_a.status_code == 200 and q_b.status_code == 200
    assert q_a.json()["cost_cents"] == q_b.json()["cost_cents"] == 21
    before_cash = cash("user:alice")

    barrier = threading.Barrier(2)
    results = []

    def _run(quote_id: str) -> None:
        client = env.new_client()
        try:
            barrier.wait(timeout=10)
            resp = client.post(
                "/news/mutations/commit",
                json={
                    "parent_variant_id": root_id,
                    "editor_id": "user:alice",
                    "new_text": new_text,
                    "quote_id": quote_id,
                },
                headers=env.auth("user:alice", key=f"conc-{quote_id[:8]}"),
            )
            results.append(resp.status_code)
        finally:
            client.close()

    threads = [
        threading.Thread(target=_run, args=(q_a.json()["quote_id"],)),
        threading.Thread(target=_run, args=(q_b.json()["quote_id"],)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
        assert not thread.is_alive()
    assert sorted(results) == [200, 409]
    assert before_cash - cash("user:alice") == pytest.approx(0.21)
    assert count_rows("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == 2
    assert mut_db.get_progress("user:alice", q_a.json()["source_id"], "MUTATE") == 2
    ledger_rows = count_rows(
        "SELECT COUNT(*) FROM ledger_entries WHERE account_id = 'user:alice' AND asset_type = 'CASH'"
    )
    assert ledger_rows == 1


# ---------------------------------------------------------------------------
# 13. Legacy routes + failed commit retry at new defaults
# ---------------------------------------------------------------------------


def test_legacy_routes_use_checked_billing_and_new_defaults(mutation_env, monkeypatch):
    env = mutation_env
    from fastapi.testclient import TestClient
    from ifrontier.app.main import app as main_app

    set_pricing(monkeypatch, **OLD)
    svc = env.service()
    card_id, root_id = create_root_news(
        svc, owner="user:alice", text=ROOT_BASE, deliver_to=["user:alice", "user:bob"]
    )
    parent_text = str(news_db.get_variant(root_id)["text"])
    assert edit_distance(parent_text, _edit_for_units(57), max_units=4096) == 57
    assert edit_distance(parent_text, _edit_for_units(56), max_units=4096) == 56
    client = TestClient(main_app)
    try:
        before = _mutation_snapshot_state()
        before_cash = cash("user:alice")
        # Legacy mutate (no quote) at 57 units: for_charge=True range guard.
        m57 = client.post(
            "/news/variants/mutate",
            json={"parent_variant_id": root_id, "editor_id": "user:alice", "new_text": _edit_for_units(57)},
            headers=env.auth("user:alice", key=f"leg-m57-{uuid4()}"),
        )
        assert m57.status_code == 400, m57.text
        assert "integer-cent range" in m57.json()["detail"]
        assert "OverflowError" not in m57.text
        # Legacy parent-linked emit at 57 units: same guard.
        e57 = client.post(
            "/news/variants/emit",
            json={
                "card_id": card_id,
                "author_id": "user:alice",
                "text": _edit_for_units(57),
                "parent_variant_id": root_id,
            },
            headers=env.auth("user:alice", key=f"leg-e57-{uuid4()}"),
        )
        assert e57.status_code == 400, e57.text
        assert "integer-cent range" in e57.json()["detail"]
        # Legacy mutate/emit at 56 units: storable amount but charge guard
        # refuses ledger precision BEFORE any ledger/version/progress write.
        m56 = client.post(
            "/news/variants/mutate",
            json={"parent_variant_id": root_id, "editor_id": "user:alice", "new_text": _edit_for_units(56)},
            headers=env.auth("user:alice", key=f"leg-m56-{uuid4()}"),
        )
        assert m56.status_code == 400, m56.text
        assert "ledger precision" in m56.json()["detail"]
        e56 = client.post(
            "/news/variants/emit",
            json={
                "card_id": card_id,
                "author_id": "user:alice",
                "text": _edit_for_units(56),
                "parent_variant_id": root_id,
            },
            headers=env.auth("user:alice", key=f"leg-e56-{uuid4()}"),
        )
        assert e56.status_code == 400, e56.text
        assert "ledger precision" in e56.json()["detail"]
        assert _mutation_snapshot_state() == before
        assert cash("user:alice") == before_cash
        assert count_rows("SELECT COUNT(*) FROM ledger_entries") == 0

        # Actual new defaults through the real legacy routes: 2 units -> 21c.
        use_code_default_pricing(monkeypatch)
        mutated = client.post(
            "/news/variants/mutate",
            json={
                "parent_variant_id": root_id,
                "editor_id": "user:alice",
                "new_text": ROOT_BASE + "xx",
            },
            headers=env.auth("user:alice", key=f"leg-new-{uuid4()}"),
        )
        assert mutated.status_code == 200, mutated.text
        mb = mutated.json()
        assert mb["edit_units"] == 2 and mb["cost_cash"] == pytest.approx(0.21)
        assert mb["new_variant_id"] != root_id
        assert before_cash - cash("user:alice") == pytest.approx(0.21)

        # Parent-linked legacy emit as Bob (root delivered to bob) also bills
        # at the new defaults and deducts from Bob's actual account.
        bob_before = cash("user:bob")
        emitted = client.post(
            "/news/variants/emit",
            json={
                "card_id": card_id,
                "author_id": "user:bob",
                "text": ROOT_BASE + "yy",
                "parent_variant_id": root_id,
            },
            headers=env.auth("user:bob", key=f"leg-new-e-{uuid4()}"),
        )
        assert emitted.status_code == 200, emitted.text
        eb = emitted.json()
        assert eb["billed"] is True and eb["edit_units"] == 2
        assert eb["cost_cash"] == pytest.approx(0.21)
        assert bob_before - cash("user:bob") == pytest.approx(0.21)
    finally:
        client.close()

    # Failed commit retry: insufficient funds rolls back quote consumption,
    # version and progress; funding the account lets the same quote succeed.
    create_account("user:poor", owner_type="user", initial_cash=0.0)
    news_db.create_user("user:poor")
    _svc, _card, _root, child_id = _create_inspection_chain(
        env, parent_text="a" * 12 + "Z" * 4, child_text="b" * 12 + "Z" * 4, deliver_child_to=("user:poor",)
    )
    poor_text = "a" * 12 + "Z" * 4
    # Deliver a readable root to poor so poor can mutate it at new defaults.
    deliver(svc, _root, "user:poor", sender="user:alice")
    ms_poor = NewsMutationService(svc)
    q_poor = ms_poor.quote_mutation(
        parent_variant_id=_root, editor_id="user:poor", new_text=poor_text + "zz"
    )
    assert q_poor["cost_cents"] == 21
    q_poor_id = q_poor["quote_id"]
    before_state = _mutation_snapshot_state()
    with pytest.raises(NewsMutationError) as failed:
        ms_poor.commit_mutation(
            editor_id="user:poor", new_text=poor_text + "zz", quote_id=q_poor_id
        )
    assert failed.value.code == "INSUFFICIENT_CASH"
    assert "insufficient cash" in failed.value.detail
    assert mut_db.get_quote(q_poor_id)["consumed_at"] is None
    assert cash("user:poor") == 0.0
    assert count_rows("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == before_state["versions"]
    assert count_rows("SELECT COUNT(*) FROM news_mutation_progress") == before_state["progress"]
    conn = get_connection()
    conn.execute("UPDATE accounts SET cash = ? WHERE account_id = ?", (10.0, "user:poor"))
    conn.commit()
    retried = ms_poor.commit_mutation(
        editor_id="user:poor", new_text=poor_text + "zz", quote_id=q_poor_id
    )
    assert retried.cost_cents == 21
    assert cash("user:poor") == pytest.approx(9.79)
    assert mut_db.get_progress("user:poor", q_poor["source_id"], "MUTATE") == 2


# ---------------------------------------------------------------------------
# 14. Expired quote and direct service precision/no-write checks
# ---------------------------------------------------------------------------


def test_expired_quote_rejected_then_requoted_at_new_defaults(mutation_env, monkeypatch):
    env = mutation_env
    use_code_default_pricing(monkeypatch)
    monkeypatch.setenv("IF_NEWS_MUTATION_QUOTE_TTL_SECONDS", "1")
    svc = env.service()
    _, root_id = create_root_news(svc, owner="user:alice", text=ROOT_BASE, deliver_to=["user:alice"])
    ms = NewsMutationService(svc)
    t0 = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
    text2 = ROOT_BASE + "xx"
    quote = ms.quote_mutation(parent_variant_id=root_id, editor_id="user:alice", new_text=text2, now=t0)
    assert quote["cost_cents"] == 21 and quote["expires_at"] == "2026-12-18T12:00:01+00:00"
    before_cash = cash("user:alice")
    with pytest.raises(NewsMutationError) as exc:
        ms.commit_mutation(
            editor_id="user:alice",
            new_text=text2,
            quote_id=quote["quote_id"],
            now=t0 + timedelta(seconds=2),
        )
    assert exc.value.status_code == 409 and exc.value.code == "QUOTE_EXPIRED"
    assert mut_db.get_quote(quote["quote_id"])["consumed_at"] is None
    assert cash("user:alice") == before_cash
    assert count_rows("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == 1
    # Re-quote at the later time and commit succeeds once.
    t1 = t0 + timedelta(seconds=2)
    q2 = ms.quote_mutation(parent_variant_id=root_id, editor_id="user:alice", new_text=text2, now=t1)
    outcome = ms.commit_mutation(
        editor_id="user:alice", new_text=text2, quote_id=q2["quote_id"], now=t1 + timedelta(milliseconds=10)
    )
    assert outcome.cost_cents == 21
    assert before_cash - cash("user:alice") == pytest.approx(0.21)
    assert count_rows("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == 2
