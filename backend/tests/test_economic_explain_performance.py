"""P3 smoke test for the economic explanation performance benchmark.

The full benchmark lives in ``backend/tools/bench_economic_explain.py``
(``--scales 1000,10000,100000``).  This test only builds a small, isolated
1000-event room and asserts that:

* the replicated history is internally consistent (schema-isomorphic events,
  ledger cash identity, rights, ACTIVE control contracts);
* every public explanation returns the expected economic facts, including
  recorded condition/transfer evidence, pending control, settlement, historical
  window, full history, comparison, public history and role review;
* the same observer gets identical results on repeated calls, unrelated
  observers get the generic denial, and two concurrent threads agree with the
  serial results;
* every read is SELECT-only: a deep logical fingerprint of the room is
  identical before/after all calls (including ``total_changes`` and
  ``PRAGMA data_version``);
* the expected scan profile exists at 1k: events / right_events / contracts
  are still full scans, while ``_ledger_entries_for_event`` and
  ``_ledger_entries_for_account`` use the new ledger indexes (no
  ``ledger_entries`` full scan); ``init_schema`` idempotently adds those
  indexes to an older room without touching data;
* flows keep their first-appearance / ledger-order semantics after replacing
  the O(flows x entries) sort;
* the wall-clock upper bounds are generous enough for a normal CI machine.

No model, no network, no real ``backend/data`` or player room is touched.
"""

from __future__ import annotations

import json
import statistics
import sys
import time
from pathlib import Path
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
TOOLS = ROOT / "tools"
for _path in (SRC, TOOLS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import bench_economic_explain as bench  # noqa: E402
from ifrontier.infra.sqlite.db import get_connection  # noqa: E402
from ifrontier.infra.sqlite.schema import init_schema  # noqa: E402
from ifrontier.services.economic_explain import (  # noqa: E402
    compare_account_paths,
    explain_account_period,
    explain_contract,
    explain_contract_execution,
    explain_public_history,
    explain_role_review,
    explain_settlement_event,
)


def _median_call(fn, repeats: int = 3):
    """Return (median seconds, last result); correctness is asserted by callers."""

    timings = []
    result = None
    for _ in range(repeats):
        started = time.perf_counter()
        result = fn()
        timings.append(time.perf_counter() - started)
    return statistics.median(timings), result


def _room(base: Path, prefix: str) -> str:
    return f"{prefix}-{uuid4().hex[:10]}"


def _assert_flow_order(period: dict) -> None:
    """Flows stay ordered by first appearance in the already-sorted entries.

    The previous implementation sorted flows by ``min(order_key(entry))`` over
    every included entry; because ``entries`` is ordered by the same
    ``order_key``, that key is exactly the first-appearance order.  Replacing
    the O(F x N) rescan must keep this contract (including same-event multi-leg
    grouping and per-flow entry order).
    """

    first_seen: list[str] = []
    seen: set[str] = set()
    for entry in period["entries"]:
        event_id = entry["event_id"]
        if event_id not in seen:
            seen.add(event_id)
            first_seen.append(event_id)
    assert [flow["event_id"] for flow in period["flows"]] == first_seen
    for flow in period["flows"]:
        matching = [entry for entry in period["entries"] if entry["event_id"] == flow["event_id"]]
        assert flow["entry_ids"] == [entry["entry_id"] for entry in matching]
        assert flow["entry_count"] == len(matching)
        assert flow["delta_cash"] == pytest.approx(
            sum(entry["delta"] for entry in matching if entry["asset_type"] == "CASH")
        )


def test_small_isolated_room_correct_read_only_and_bounded(tmp_path):
    base = tmp_path / "rooms"
    room = _room(base, "perf-smoke")
    with bench.isolated_env(base, room, bench.REFERENCE_NOW):
        info = bench.build_benchmark_room(base, room, 1000)
        m = info["measured"]

        # --- 1. fixture shape / invariants --------------------------------
        assert info["event_count"] == 1000
        assert info["deal_count"] == 152 and info["extra_news"] == 4
        assert info["bluegold_event_count"] == 74
        assert info["live_contract_count"] == 2
        assert info["active_contracts"] == 2
        assert info["settled_contracts"] == info["contract_count"] - 2
        assert info["ledger_count"] == 626  # 4*152 replicated + 14 bluegold + 4 live
        assert info["rights_count"] == 153  # 152 replicated + 1 bluegold
        assert info["right_event_count"] == 306  # 2*152 replicated + 2 bluegold
        assert info["account_count"] == 228  # 200 fixture + 1 issuer + 27 bluegold/seed
        assert info["invariants"]["event_budget_exact"] is True
        assert info["invariants"]["cash_identity"] == {
            "accounts_checked": 200,
            "max_abs_error": 0.0,
        }
        assert info["invariants"]["ledger_linked_to_rule_events"] == info["ledger_count"]
        comp = info["composition"]
        for event_type in (
            "EventType.CONTRACT_CREATED",
            "EventType.CONTRACT_SIGNED",
            "EventType.CONTRACT_ACTIVATED",
            "EventType.CONTRACT_RULE_EXECUTED",
            "EventType.NEWS_BROADCASTED",
        ):
            assert comp.get(event_type, 0) > 0, event_type
        assert comp["EventType.CONTRACT_SIGNED"] == 2 * info["deal_count"] + 2 * 2 + 10

        payer = m["payer"]
        observer = m["observer"]
        cid = m["contract_id"]
        sid = m["settlement_event_id"]
        live_cid = info["live_contract_measured"]
        assert payer == "user:payer:00" and observer == "user:payer:00"
        assert m["n_payer_deals"] == 2
        assert m["expected_opening_cash"] == 17000.0
        assert m["expected_closing_cash"] == 2800.0
        assert m["expected_entries_full"] == 6
        assert m["expected_window_entries"] == 2

        before = bench.read_only_state(base, room, deep=True)

        # --- 2. single execution (condition + transfer evidence) ----------
        ex = explain_contract_execution(cid, observer=observer, rule_id="r1")
        assert ex["status"] == "ok" and ex["explanation"] == "contract_execution"
        assert ex["condition"]["evidence_status"] == "recorded"
        assert ex["condition"]["result"] is True
        reading = ex["condition"]["readings"][0]
        assert reading["ref"] == f"cash:{payer}"
        assert reading["value"] == pytest.approx(10000.0)
        assert reading["value_status"] == "recorded"
        assert ex["transfer_evidence"]["fill_ratio"] == pytest.approx(1.0)
        assert ex["formula"]["status"] == "known"
        assert ex["formula"]["cash_total"] == pytest.approx(7000.0)
        assert ex["actual"]["state"] == "paid"
        assert ex["actual"]["cash_total"] == pytest.approx(7000.0)
        assert ex["actual"]["leg_count"] == 2
        assert ex["claims"]["can_claim_money_arrived"] is True
        assert ex["claims"]["can_claim_rights_transferred"] is True
        assert ex["claims"]["can_claim_right_used"] is False
        assert ex["claims"]["can_claim_formula_obligation_paid_in_full"] is True
        assert len(ex["rights"]["transfers"]) == 1
        assert ex["coverage"]["complete"] is True
        assert ex["coverage"]["degraded"] is False

        # Generic denial for an unrelated observer; nothing about the deal leaks.
        denied = explain_contract_execution(cid, observer="user:mallory", rule_id="r1")
        assert denied["status"] == "denied"
        denied_blob = json.dumps(denied, ensure_ascii=False)
        for secret in ("7000", payer, cid, "bench deal"):
            assert secret not in denied_blob

        # --- 3. contract view (settled + pending control) -----------------
        ct = explain_contract(cid, observer=observer)
        assert ct["status"] == "ok" and ct["explanation"] == "contract"
        assert len(ct["executions"]) == 1
        assert ct["executions"][0]["actual"]["cash_total"] == pytest.approx(7000.0)
        assert ct["control"]["status"] == "no_pending_rules"
        assert ct["pending_rules"] == []
        assert ct["actual_totals"]["cash_total"] == pytest.approx(7000.0)
        assert ct["claims"]["can_claim_money_arrived"] is True

        lv = explain_contract(live_cid, observer=observer)
        assert lv["status"] == "ok"
        assert lv["control"]["status"] == "pending_rules"
        assert lv["control"]["contract_status_current"] == "ACTIVE"
        assert len(lv["pending_rules"]) == 1
        assert lv["pending_rules"][0]["rule_id"] == "live_0"
        assert lv["pending_rules"][0]["runs_observed"] == 1

        # --- 4. settlement by its own event identity ----------------------
        se = explain_settlement_event(sid, observer=observer)
        assert se["status"] == "ok" and se["explanation"] == "contract_execution"
        assert se["actual"]["cash_total"] == pytest.approx(7000.0)
        assert se["claims"]["can_claim_money_arrived"] is True
        assert se["target"]["settlement_event_id"] == sid
        assert se["target"]["contract_id"] == cid

        # --- 5. account periods: window vs full history -------------------
        full = explain_account_period(payer, observer=observer)
        assert full["status"] == "ok"
        assert len(full["entries"]) == m["expected_entries_full"] == 6
        assert len(full["flows"]) == m["n_payer_deals"] + info["live_contract_count"] == 4
        assert full["reconciliation"]["cash_closing"] == pytest.approx(2800.0)
        assert full["reconciliation"]["cash_opening_implied"] == pytest.approx(17000.0)
        assert full["reconciliation"]["cash_delta_period"] == pytest.approx(-14200.0)
        assert full["reconciliation"]["cash_identity_holds"] is True
        assert full["reconciliation"]["closing_from_current_snapshot"] is True
        assert full["coverage"]["ledger_reconciliation_complete"] is True
        assert full["coverage"]["full_historical_evidence"] is True
        assert len(full["obligations"]["pending_rules"]) == 2
        assert len(full["rights"]["by_credential"]) == 2
        assert len(full["rights"]["events"]) == 4
        assert full["claims"]["can_claim_cash_delta"] is True
        assert full["claims"]["can_claim_still_owed"] is False
        _assert_flow_order(full)

        win = explain_account_period(
            payer, observer=observer, from_at=m["window_from"], to_at=m["window_to"]
        )
        assert win["status"] == "ok"
        assert len(win["entries"]) == m["expected_window_entries"] == 2
        assert win["reconciliation"]["cash_delta_period"] == pytest.approx(-7000.0)
        assert win["reconciliation"]["cash_closing"] is None
        assert win["reconciliation"]["cash_identity_holds"] is None
        assert win["reconciliation"]["closing_from_current_snapshot"] is False
        assert win["coverage"]["degraded"] is True
        assert "closing_balance_at_cutoff_unknown" in win["coverage"]["missing"]
        _assert_flow_order(win)

        # Another observer cannot read this account's period (generic denial).
        denied_period = explain_account_period(payer, observer="user:mallory")
        assert denied_period["status"] == "denied"

        # --- 6. compare_account_paths writes nothing ----------------------
        baselines = [
            {
                "label": "no deals",
                "opening_cash": m["expected_opening_cash"],
                "flows": [],
                "starting_point": "start of history",
                "assumptions": ["no replicated deal occurred"],
            },
            {
                "label": "half deals",
                "opening_cash": m["expected_opening_cash"],
                "flows": [{"label": "half cash outflow", "delta": -7000.0 * (m["n_payer_deals"] // 2)}],
                "starting_point": "same opening; only half the deals",
                "assumptions": ["only half of the payer's deals occurred"],
            },
        ]
        cmp = compare_account_paths(payer, observer=observer, baselines=baselines)
        assert cmp["status"] == "ok" and cmp["explanation"] == "account_comparison"
        assert cmp["comparison"]["writes_ledger"] is False
        assert cmp["comparison"]["actual"]["cash_ending"] == pytest.approx(2800.0)
        assert cmp["comparison"]["actual"]["cash_delta_period"] == pytest.approx(
            full["reconciliation"]["cash_delta_period"]
        )
        b0, b1 = cmp["comparison"]["baselines"]
        assert b0["ending_cash"] == pytest.approx(17000.0)
        assert b0["actual_advantage_vs_baseline"] == pytest.approx(2800.0 - 17000.0)
        assert b1["ending_cash"] == pytest.approx(17000.0 - 7000.0)
        assert b1["actual_advantage_vs_baseline"] == pytest.approx(2800.0 - 10000.0)
        assert all(item["is_hypothetical"] is True and item["writes_ledger"] is False for item in (b0, b1))

        # --- 7. public history and role review (real blue-gold state) -----
        pub = explain_public_history()
        assert pub["status"] == "ok" and pub["audience"] == "public"
        assert pub["entry_count"] == 4
        assert pub["claims"]["only_explicit_public_entries"] is True
        assert "user:" not in json.dumps(pub["entries"], ensure_ascii=False)

        review = explain_role_review("bank", observer="user:bank")
        assert review["status"] == "ok" and review["role"] == "bank"
        assert review["claims"]["can_claim_money_arrived"] is False
        assert explain_role_review("bank", observer="user:mallory")["status"] == "denied"
        assert explain_role_review("nobody", observer="user:bank")["status"] == "denied"

        # --- 8. determinism and read-only deep fingerprint -----------------
        assert explain_contract_execution(cid, observer=observer, rule_id="r1") == ex
        assert explain_contract(cid, observer=observer) == ct
        assert explain_account_period(payer, observer=observer) == full
        assert explain_settlement_event(sid, observer=observer) == se
        assert explain_public_history() == pub
        assert explain_role_review("bank", observer="user:bank") == review

        after = bench.read_only_state(base, room, deep=True)
        assert after == before, "reads must not change any row, cash, right or game_meta"

        # --- 9. scan profile at 1k: events/contracts/right_events full ------
        #         scans remain; ledger lookups must use the new indexes.
        stats_load = bench.run_stats(base, room, bench._load_all_events, table_counts=info["table_counts"])
        assert stats_load["rows_fetched"] == info["event_count"] + 1  # +1 for _table_exists
        assert stats_load["rows_examined_est"] == info["event_count"] + 1
        assert stats_load["full_scan_tables"]["events"]["scans"] == 1
        assert stats_load["unproxied_selects"] == 0

        stats_right = bench.run_stats(
            base, room, bench._all_right_events, table_counts=info["table_counts"]
        )
        assert stats_right["rows_fetched"] == info["right_event_count"] + 1
        assert stats_right["full_scan_tables"]["right_events"]["scans"] == 1

        stats_ledger = bench.run_stats(
            base,
            room,
            lambda: bench._ledger_entries_for_event(sid),
            table_counts=info["table_counts"],
        )
        assert stats_ledger["rows_fetched"] == 5  # 1 for _table_exists + 4 ledger rows
        assert stats_ledger["full_scan_tables"] == {}
        assert stats_ledger["rows_examined_est"] == stats_ledger["rows_fetched"]

        stats_ledger_account = bench.run_stats(
            base,
            room,
            lambda: bench._ledger_entries_for_account(payer),
            table_counts=info["table_counts"],
        )
        assert stats_ledger_account["rows_fetched"] == m["expected_entries_full"] + 1 == 7
        assert stats_ledger_account["full_scan_tables"] == {}
        assert stats_ledger_account["rows_examined_est"] == stats_ledger_account["rows_fetched"]

        stats_exec = bench.run_stats(
            base,
            room,
            lambda: explain_contract_execution(cid, observer=observer, rule_id="r1"),
            table_counts=info["table_counts"],
        )
        assert "ledger_entries" not in stats_exec["full_scan_tables"]
        assert stats_exec["full_scan_tables"] == {}
        assert stats_exec["rows_examined_est"] == stats_exec["rows_fetched"]
        assert stats_exec["sql_selects"] >= 8
        assert stats_exec["unproxied_selects"] == 0
        assert stats_exec["memory_mode"] == "rss"
        assert stats_exec["peak_memory_mb"] > 0

        stats_period = bench.run_stats(
            base,
            room,
            lambda: explain_account_period(payer, observer=observer),
            table_counts=info["table_counts"],
        )
        assert "events" in stats_period["full_scan_tables"]
        assert "contracts" in stats_period["full_scan_tables"]
        assert "right_events" in stats_period["full_scan_tables"]
        assert "ledger_entries" not in stats_period["full_scan_tables"]
        # Before the ledger indexes this was 4,818 at 1k (5 ledger full scans,
        # 626 rows each).  With indexes it must stay below one extra ledger
        # table's worth of examined rows over the fetched rows.
        assert stats_period["rows_examined_est"] < stats_period["rows_fetched"] + info["ledger_count"]

        # The instrumented runs themselves are read-only.
        assert bench.read_only_state(base, room, deep=True) == before

        # --- 10. two-thread concurrent reads agree with serial -------------
        conc = bench.run_concurrent_reads(base, info)
        assert conc["stable"] is True
        assert conc["errors"] == {}
        assert conc["alive_threads"] == []
        assert conc["matches_serial"] == {"A": True, "B": True}
        assert conc["read_only_unchanged"] is True
        assert bench.read_only_state(base, room, deep=True) == before

        # --- 11. generous wall-clock upper bounds (smoke, not a benchmark) --
        load_s, _ = _median_call(bench._load_all_events, repeats=3)
        exec_s, _ = _median_call(
            lambda: explain_contract_execution(cid, observer=observer, rule_id="r1"), repeats=3
        )
        contract_s, _ = _median_call(lambda: explain_contract(cid, observer=observer), repeats=3)
        settle_s, _ = _median_call(lambda: explain_settlement_event(sid, observer=observer), repeats=3)
        full_s, _ = _median_call(lambda: explain_account_period(payer, observer=observer), repeats=3)
        cmp_s, _ = _median_call(
            lambda: compare_account_paths(payer, observer=observer, baselines=baselines), repeats=3
        )
        assert info["build_seconds"] < 60.0
        assert load_s < 2.0
        assert exec_s < 3.0
        assert contract_s < 3.0
        assert settle_s < 5.0
        assert full_s < 10.0
        assert cmp_s < 10.0


def test_hub_account_period_flow_path_is_read_only(tmp_path):
    """Small hub room: every deal belongs to one account (many flows/entries)."""

    base = tmp_path / "rooms"
    room = _room(base, "perf-hub")
    with bench.isolated_env(base, room, bench.REFERENCE_NOW):
        info = bench.build_hub_room(base, room, 80)
        assert info["deal_count"] == 80
        assert info["event_count"] == 480  # 5 contract events + 1 news per deal
        assert info["ledger_count"] == 320
        assert info["flows"] == 80 and info["entries"] == 160
        assert info["invariants"]["event_budget_exact"] is True
        assert info["invariants"]["cash_identity"]["accounts_checked"] == 3

        before = bench.read_only_state(base, room, deep=True)
        period = explain_account_period("user:hub", observer="user:hub")
        assert period["status"] == "ok"
        assert len(period["entries"]) == 160
        assert len(period["flows"]) == 80
        _assert_flow_order(period)
        assert len(period["rights"]["by_credential"]) == 80
        assert period["reconciliation"]["cash_closing"] == pytest.approx(3000.0)
        assert period["reconciliation"]["cash_opening_implied"] == pytest.approx(
            10000.0 + 7000.0 * 79
        )
        assert period["reconciliation"]["cash_identity_holds"] is True
        assert period["obligations"]["pending_rules"] == []
        assert bench.read_only_state(base, room, deep=True) == before


def test_ledger_indexes_are_created_idempotently_on_existing_db(tmp_path):
    """Existing rooms get the two ledger indexes via a data-preserving init."""

    base = tmp_path / "rooms"
    room = _room(base, "perf-index")
    with bench.isolated_env(base, room, bench.REFERENCE_NOW):
        bench.build_benchmark_room(base, room, 1000)
        conn = get_connection()

        def _index_names() -> set[str]:
            return {str(row["name"]) for row in conn.execute("PRAGMA index_list(ledger_entries)")}

        expected = {"idx_ledger_entries_event_id", "idx_ledger_entries_account_id"}
        assert expected <= _index_names()

        # Simulate an older room created before these indexes existed.
        conn.execute("DROP INDEX IF EXISTS idx_ledger_entries_event_id")
        conn.execute("DROP INDEX IF EXISTS idx_ledger_entries_account_id")
        conn.commit()
        assert not (expected & _index_names())

        before = bench.fingerprint_room(base, room, deep=True)
        init_schema()  # must only (re)create schema objects, not rewrite history
        after = bench.fingerprint_room(base, room, deep=True)
        assert expected <= _index_names()
        assert after == before, "re-running init_schema must not change rows, balances or rights"
