"""Core acceptance tests for bounded read-only contract-choice counterfactuals.

Covers successful/default/partial rule execution, manual settlement, RIGHT
lock/expiry and successful atomic CASH+RIGHT swaps, multi-rule ``run_rules``
selection, and observer-scoped disclosure (payer owner vs counterparty vs
stranger).  Isolation, time/clock, concurrency, old-evidence and refusal
boundaries live in ``test_economic_counterfactual_boundaries.py``.

All cases use a real isolated SQLite room under ``tmp_path``; no model, network
or shared player database is touched.
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
TESTS = Path(__file__).resolve().parent
for _path in (SRC, TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from ifrontier.infra.sqlite.contracts import get_contract as get_contract_record
from ifrontier.infra.sqlite.db import close_connection, get_connection
from ifrontier.infra.sqlite.ledger import get_snapshot
from ifrontier.infra.sqlite.rights import get_right_row
from ifrontier.services import rights as rights_service
from ifrontier.services.economic_explain import (
    explain_contract,
    simulate_contract_rule_choice,
)
from counterfactual_test_helpers import (  # noqa: E402
    ALL_OR_NOTHING,
    T0,
    T1,
    UUID_RE,
    _assert_clean_formal_state,
    _assert_no_temp_left,
    _blob,
    _create,
    _event_rows,
    _fingerprint,
    _ledger_rows,
    _normalise_ids,
    _real_rule_explanation,
    _real_settle_explanation,
    _rule,
    _seed,
    _semantic_explanation,
    _service,
    _transfer,
    _two_worlds_payee_view,
    env,
)


def test_run_rules_success_matches_real_execution_and_keeps_formal_state_untouched(env):
    room = env.new_room()
    env.set_time(T0)
    _seed("user:payer", 10000.0)
    _seed("user:payee", 0.0)
    _seed("user:other", 0.0)
    service = _service()
    condition = {"op": ">=", "left": {"var": "cash:user:payer"}, "right": 5000}
    cid = _create(
        service,
        title="counterfactual success",
        parties=["user:payer", "user:payee"],
        required_signers=["user:payer", "user:payee"],
        creator="user:payer",
        rules=[_rule("r_pay", [_transfer("user:payer", "user:payee", 3000.0)], condition=condition)],
        default_policy=ALL_OR_NOTHING,
        trigger_policy={"run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"}},
    )
    before_fp = _fingerprint()
    formal_before = explain_contract(cid, observer="user:payer", as_of=T0)

    result = simulate_contract_rule_choice(cid, observer="user:payer", actor_id="user:payer")

    # -- envelope / explicit formal-vs-hypothetical separation -----------------
    assert result["explanation"] == "contract_rule_choice_counterfactual"
    assert result["status"] == "ok"
    assert result["kind"] == "counterfactual"
    assert result["is_hypothetical"] is True
    assert result["writes_formal_state"] is False
    assert result["side_effects"]["formal_ledger"] is False
    assert result["side_effects"]["formal_events"] is False
    assert result["side_effects"]["formal_clock"] is False
    assert result["side_effects"]["official_messages"] is False
    assert result["side_effects"]["model_calls"] is False
    assert "假设试算" in result["summary"]
    assert "不是已发生事实" in result["summary"]
    assert "正式当前状态为 ACTIVE" in result["summary"]
    assert "不承诺未来" in result["summary"]

    formal = result["formal"]
    assert formal["is_formal_fact"] is True
    assert formal["contract_status"] == "ACTIVE"
    assert formal["rule_runs"] == {}
    assert formal["explanation"] == formal_before
    assert formal["explanation"]["executions"] == []
    assert formal["explanation"]["executed_count"] == 0

    hypothetical = result["hypothetical"]
    assert hypothetical["is_hypothetical"] is True
    assert hypothetical["is_formal_fact"] is False
    assert hypothetical["projected_contract_status"] == "SETTLED"
    assert hypothetical["projected_rule_runs"] == {"r_pay": 1}
    assert hypothetical["predicted_cash_total"] == pytest.approx(3000.0)
    assert hypothetical["predicted_entries"] == [
        {
            "outcome_index": 0,
            "rule_id": "r_pay",
            "kind": "rule",
            "from": "user:payer",
            "to": "user:payee",
            "asset_type": "CASH",
            "symbol": "CASH",
            "quantity": 3000.0,
            "unit": "credit",
            "is_hypothetical": True,
        }
    ]
    assert hypothetical["predicted_changes"] == [
        {"account": "user:payee", "asset_type": "CASH", "symbol": "CASH", "delta": 3000.0, "unit": "credit", "entry_count": 1, "is_hypothetical": True},
        {"account": "user:payer", "asset_type": "CASH", "symbol": "CASH", "delta": -3000.0, "unit": "credit", "entry_count": 1, "is_hypothetical": True},
    ]
    outcome = hypothetical["outcomes"][0]
    assert outcome["rule_id"] == "r_pay"
    assert outcome["execution_state"] == "executed_paid"
    assert outcome["executed"] is True
    assert outcome["terms"]["status"] == "proven"
    assert outcome["terms"]["version"] == "derived:1"
    assert outcome["executed_at"] == T0
    assert hypothetical["executed_at"] == T0
    assert result["request"] == {
        "action": "run_rules",
        "rule_id": None,
        "actor_id": "user:payer",
        "observer": "user:payer",
        "as_of_requested": None,
        "contract_id": cid,
    }
    assert outcome["receipt_written"] is True
    assert outcome["receipt_written"] is True and outcome["event_ref"] == "hyp-event-1"
    hyp_explanation = outcome["explanation"]
    assert hyp_explanation["counterfactual_context"]["is_hypothetical"] is True
    assert hyp_explanation["counterfactual_context"]["not_formal_fact"] is True
    assert hyp_explanation["summary"].startswith("【试算世界·假设，不是正式事实】")
    assert hyp_explanation["condition"]["result"] is True
    assert hyp_explanation["target"]["rule_id"] == "r_pay"
    assert hyp_explanation["terms"]["version"] == "derived:1"
    assert hyp_explanation["condition"]["readings"][0]["ref"] == "cash:user:payer"
    assert hyp_explanation["condition"]["readings"][0]["value"] == pytest.approx(10000.0)
    assert hyp_explanation["formula"]["cash_total"] == pytest.approx(3000.0)
    assert hyp_explanation["formula"]["fill_ratio"] == pytest.approx(1.0)
    assert hyp_explanation["actual"]["state"] == "paid"
    assert hyp_explanation["actual"]["cash_total"] == pytest.approx(3000.0)
    assert [leg["quantity"] for leg in hyp_explanation["actual"]["legs"]] == [3000.0]
    assert hyp_explanation["settlement"]["contract_status_current"] == "SETTLED"
    assert "isolated simulation snapshot" in hyp_explanation["settlement"]["status_source"]
    assert all(
        entry.get("ledger_entry_ids", []) == [] or all(
            str(x).startswith("hyp-") for x in entry.get("ledger_entry_ids", [])
        )
        for entry in hyp_explanation["actual"]["legs"]
    )
    assert hypothetical["claims_if_simulated"]["can_claim_money_arrived"] is True
    # No simulated UUIDs leak into the stable output: every UUID that remains
    # is a formal contract/event id the observer may already read.
    allowed_formal_ids = {cid} | {row["event_id"] for row in _event_rows(cid)}
    assert set(UUID_RE.findall(_blob(result["hypothetical"]))) <= allowed_formal_ids
    assert "hyp-event-1" in _blob(result["hypothetical"])
    assert not UUID_RE.search(_blob(result["comparison"]))

    comparison = result["comparison"]
    assert comparison["formal_contract_status"] == "ACTIVE"
    assert comparison["projected_contract_status"] == "SETTLED"
    assert comparison["status_would_change"] is True
    assert comparison["formal_rule_runs"] == {}
    assert comparison["projected_rule_runs"] == {"r_pay": 1}
    assert comparison["rule_runs_would_change"] == {"r_pay": {"before": 0, "after": 1}}
    assert comparison["predicted_new_ledger_legs"] == 1
    assert comparison["predicted_cash_total"] == pytest.approx(3000.0)
    assert comparison["formal_actual_remains_unchanged"] is True

    # -- formal state really untouched ---------------------------------------
    _assert_clean_formal_state(
        env,
        before_fp,
        cid,
        cash={"user:payer": 10000.0, "user:payee": 0.0, "user:other": 0.0},
    )
    assert explain_contract(cid, observer="user:payer", as_of=T0) == formal_before
    assert _event_rows(cid, "rule_executed") == []
    # No messages / news can be attributed to the trial.
    assert get_connection().execute("SELECT COUNT(*) FROM chat_messages").fetchone()[0] == 0

    # -- repeat and reconnect are stable and still do not write ---------------
    repeat = simulate_contract_rule_choice(cid, observer="user:payer", actor_id="user:payer")
    assert repeat == result
    assert _fingerprint() == before_fp
    _assert_no_temp_left(env)

    with env.use(room):
        close_connection(room)
        reconnected = simulate_contract_rule_choice(
            cid, observer="user:payer", actor_id="user:payer"
        )
    assert reconnected == result
    assert _fingerprint() == before_fp
    _assert_no_temp_left(env)

    # -- the subsequent real execution uses the same input and matches --------
    service.run_rules(contract_id=cid, actor_id="user:payer")
    real_explanation = _real_rule_explanation(cid, "user:payer", "r_pay")
    assert _semantic_explanation(hyp_explanation) == _semantic_explanation(real_explanation)
    real_row = get_contract_record(cid)
    assert real_row.status == hypothetical["projected_contract_status"] == "SETTLED"
    assert real_row.rule_state == hypothetical["projected_rule_state"]
    assert get_snapshot("user:payer").cash == pytest.approx(7000.0)
    assert get_snapshot("user:payee").cash == pytest.approx(3000.0)
    real_events = _event_rows(cid, "rule_executed")
    assert len(real_events) == 1
    real_ledger = _ledger_rows(real_events[0]["payload"].get("settlement_event_id"))
    assert sorted((row["account_id"], row["asset_type"], row["delta"]) for row in real_ledger) == [
        ("user:payee", "CASH", 3000.0),
        ("user:payer", "CASH", -3000.0),
    ]
    # The real run happened after the trial; it is now a formal fact.
    assert _fingerprint() != before_fp
    assert explain_contract(cid, observer="user:payer", as_of=T0)["executed_count"] == 1

    # Terminal contract: a fresh trial is refused and writes nothing.
    terminal_fp = _fingerprint()
    terminal = simulate_contract_rule_choice(cid, observer="user:payer", actor_id="user:payer")
    assert terminal["status"] == "not_feasible"
    assert terminal["feasibility"]["code"] == "contract_not_active"
    assert terminal["hypothetical"] is None
    assert _fingerprint() == terminal_fp
    _assert_no_temp_left(env)

@pytest.mark.parametrize(
    "case",
    ["all_or_nothing_shortfall", "partial_fill", "multi_leg_atomic_shortfall"],
)
def test_default_and_partial_fill_estimates_match_real_execution(env, case):
    room = env.new_room()
    env.set_time(T0)
    if case == "all_or_nothing_shortfall":
        _seed("user:payer", 10000.0)
        _seed("user:payee", 0.0)
        transfers = [_transfer("user:payer", "user:payee", 15000.0)]
        policy = ALL_OR_NOTHING
        expected_entries = []
        expected_cash = 0.0
        expected_state = "executed_defaulted_zero_paid"
        expected_reason = "insufficient_cash"
        expected_status = "DEFAULTED"
    elif case == "partial_fill":
        _seed("user:payer", 6000.0)
        _seed("user:payee", 0.0)
        transfers = [_transfer("user:payer", "user:payee", 10000.0)]
        policy = None  # min_fill_ratio defaults to 0 -> 0.6 proportional fill
        expected_entries = [("user:payer", "user:payee", 6000.0)]
        expected_cash = 6000.0
        expected_state = "executed_defaulted_partial"
        expected_reason = "insufficient_cash"
        expected_status = "DEFAULTED"
    else:
        _seed("user:payer", 10000.0)
        _seed("user:backup", 3000.0)
        _seed("user:payee", 0.0)
        transfers = [
            _transfer("user:payer", "user:payee", 5000.0),
            _transfer("user:backup", "user:payee", 5000.0),
        ]
        policy = ALL_OR_NOTHING
        expected_entries = []
        expected_cash = 0.0
        expected_state = "executed_defaulted_zero_paid"
        expected_reason = "insufficient_cash"
        expected_status = "DEFAULTED"

    service = _service()
    cid = _create(
        service,
        title=f"counterfactual {case}",
        parties=["user:payer", "user:payee"] + (["user:backup"] if case == "multi_leg_atomic_shortfall" else []),
        required_signers=[
            "user:payer",
            "user:payee",
        ]
        + (["user:backup"] if case == "multi_leg_atomic_shortfall" else []),
        creator="user:payer",
        rules=[_rule("r_pay", transfers)],
        default_policy=policy,
        trigger_policy={"run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"}},
    )
    before_fp = _fingerprint()
    # The multi-payer case is observed by the *short* payer so its own
    # availability/reason is visible; the other payer stays redacted.
    observer_and_actor = (
        "user:backup" if case == "multi_leg_atomic_shortfall" else "user:payer"
    )

    result = simulate_contract_rule_choice(
        cid, observer=observer_and_actor, actor_id=observer_and_actor
    )
    assert result["status"] == "ok"
    assert _fingerprint() == before_fp
    assert get_contract_record(cid).status == "ACTIVE"
    assert _event_rows(cid, "rule_executed") == []
    assert _ledger_rows() == []
    _assert_no_temp_left(env)

    hyp = result["hypothetical"]
    outcome = hyp["outcomes"][0]
    assert outcome["execution_state"] == expected_state
    assert hyp["projected_contract_status"] == expected_status
    assert hyp["projected_rule_runs"] == {"r_pay": 1}
    assert hyp["predicted_cash_total"] == pytest.approx(expected_cash)
    assert sorted(
        (entry["from"], entry["to"], entry["quantity"]) for entry in hyp["predicted_entries"]
    ) == sorted(expected_entries)
    expl = outcome["explanation"]
    assert expl["actual"]["state"] == ("paid" if expected_cash else "executed_zero_paid")
    assert expl["actual"]["cash_total"] == pytest.approx(expected_cash)
    assert expl["formula"]["cash_total"] == pytest.approx(
        sum(float(t["quantity"]) for t in transfers)
    )
    if case == "partial_fill":
        assert expl["formula"]["fill_ratio"] == pytest.approx(0.6)
        assert expl["formula"]["shortfall_vs_actual"]["cash_total"] == pytest.approx(4000.0)
    else:
        assert expl["formula"]["fill_ratio"] == pytest.approx(0.0)
    default_evidence = expl["default_evidence"]
    assert default_evidence["default_occurred"] is True
    assert expected_reason in default_evidence["reason_codes"]
    short_payer = "user:backup" if case == "multi_leg_atomic_shortfall" else "user:payer"
    short_reason = next(
        item for item in default_evidence["reasons"] if item["from"] == short_payer
    )
    assert short_reason["reason"] == "insufficient_cash"
    assert short_reason["available"] < short_reason["required"]
    if case == "multi_leg_atomic_shortfall":
        # All-or-nothing: even the funded first payer pays nothing.
        assert hyp["predicted_entries"] == []
        assert expl["actual"]["state"] == "executed_zero_paid"
        assert default_evidence["fill_ratio"] == pytest.approx(0.0)
        assert default_evidence["shortfall_by_from"]["user:backup"]["CASH:CASH"] == pytest.approx(5000.0)
        # The other payer's shortfall is redacted for the short-payer observer.
        assert default_evidence["shortfall_by_from"]["user:payer"]["CASH:CASH"] is None
    elif case == "all_or_nothing_shortfall":
        assert expl["formula"]["shortfall_vs_actual"]["cash_total"] == pytest.approx(15000.0)

    # Real execution at the same frozen instant is identical.
    service.run_rules(contract_id=cid, actor_id=observer_and_actor)
    real = _real_rule_explanation(cid, observer_and_actor, "r_pay")
    assert _semantic_explanation(expl) == _semantic_explanation(real)
    row = get_contract_record(cid)
    assert row.status == expected_status
    assert row.rule_state == hyp["projected_rule_state"]
    real_events = _event_rows(cid, "rule_executed")
    assert len(real_events) == 1
    real_ledger = _ledger_rows(real_events[0]["payload"].get("settlement_event_id"))
    assert sorted(
        (r["account_id"], r["delta"]) for r in real_ledger if r["delta"] < 0
    ) == sorted((entry["from"], -entry["quantity"]) for entry in hyp["predicted_entries"])
    # Trial wrote nothing; only the real execution changed the formal state.
    assert _fingerprint() != before_fp

def test_manual_settle_success_and_default_match_real_execution(env):
    room = env.new_room()
    env.set_time(T0)
    _seed("user:g", 5000.0)
    _seed("user:h", 0.0)
    _seed("user:i", 3000.0)
    _seed("user:j", 0.0)
    service = _service()

    # -- success ---------------------------------------------------------------
    ok_cid = _create(
        service,
        title="manual settle ok",
        parties=["user:g", "user:h"],
        required_signers=["user:g", "user:h"],
        creator="user:g",
        transfers=[_transfer("user:g", "user:h", 1000.0)],
        kind="CUSTOM",
        trigger_policy={"settle": {"actor_scope": "ANY_PARTY"}},
    )
    before_fp = _fingerprint()
    ok_result = simulate_contract_rule_choice(
        ok_cid, observer="user:g", actor_id="user:g", action="settle"
    )
    assert ok_result["status"] == "ok"
    assert _fingerprint() == before_fp
    ok_hyp = ok_result["hypothetical"]
    assert ok_hyp["action"] == "settle"
    assert ok_hyp["projected_contract_status"] == "SETTLED"
    assert ok_hyp["outcomes"][0]["kind"] == "manual_settle"
    assert ok_hyp["outcomes"][0]["execution_state"] == "executed_paid"
    assert ok_hyp["predicted_entries"] == [
        {
            "outcome_index": 0,
            "rule_id": None,
            "kind": "manual_settle",
            "from": "user:g",
            "to": "user:h",
            "asset_type": "CASH",
            "symbol": "CASH",
            "quantity": 1000.0,
            "unit": "credit",
            "is_hypothetical": True,
        }
    ]
    assert ok_result["formal"]["contract_status"] == "ACTIVE"
    assert "手动 settle" in ok_result["summary"]
    _assert_clean_formal_state(
        env, before_fp, ok_cid, cash={"user:g": 5000.0, "user:h": 0.0, "user:i": 3000.0, "user:j": 0.0}
    )
    assert _event_rows(ok_cid, "rule_executed") == []
    assert _event_rows(ok_cid, "settled") == []

    service.settle_contract(contract_id=ok_cid, actor_id="user:g")
    real_ok = _real_settle_explanation(ok_cid, "user:g")
    assert _semantic_explanation(ok_hyp["outcomes"][0]["explanation"]) == _semantic_explanation(
        real_ok
    )
    assert get_snapshot("user:g").cash == pytest.approx(4000.0)
    assert get_snapshot("user:h").cash == pytest.approx(1000.0)
    assert get_contract_record(ok_cid).status == "SETTLED"
    settled_events = _event_rows(ok_cid, "settled")
    assert len(settled_events) == 1

    # -- default (partial fill under default min_fill_ratio=0) -----------------
    default_cid = _create(
        service,
        title="manual settle default",
        parties=["user:i", "user:j"],
        required_signers=["user:i", "user:j"],
        creator="user:i",
        transfers=[_transfer("user:i", "user:j", 5000.0)],
        kind="CUSTOM",
        trigger_policy={"settle": {"actor_scope": "ANY_PARTY"}},
    )
    before_default_fp = _fingerprint()
    default_result = simulate_contract_rule_choice(
        default_cid, observer="user:i", actor_id="user:i", action="settle"
    )
    assert default_result["status"] == "ok"
    assert _fingerprint() == before_default_fp
    default_hyp = default_result["hypothetical"]
    default_outcome = default_hyp["outcomes"][0]
    assert default_outcome["execution_state"] == "executed_defaulted_partial"
    assert default_hyp["projected_contract_status"] == "DEFAULTED"
    assert default_hyp["predicted_cash_total"] == pytest.approx(3000.0)
    assert default_hyp["predicted_entries"][0]["quantity"] == pytest.approx(3000.0)
    default_expl = default_outcome["explanation"]
    assert default_expl["formula"]["fill_ratio"] == pytest.approx(0.6)
    assert default_expl["formula"]["shortfall_vs_actual"]["cash_total"] == pytest.approx(2000.0)
    assert default_expl["default_evidence"]["reason_codes"] == ["insufficient_cash"]
    assert default_expl["default_evidence"]["default_occurred"] is True
    assert "违约" in default_result["summary"]
    _assert_clean_formal_state(
        env, before_default_fp, default_cid, cash={"user:i": 3000.0, "user:j": 0.0}
    )

    service.settle_contract(contract_id=default_cid, actor_id="user:i")
    real_default = _real_settle_explanation(default_cid, "user:i")
    assert _semantic_explanation(default_expl) == _semantic_explanation(real_default)
    assert get_snapshot("user:i").cash == pytest.approx(0.0)
    assert get_snapshot("user:j").cash == pytest.approx(3000.0)
    assert get_contract_record(default_cid).status == "DEFAULTED"
    # Manual settle writes CONTRACT_DEFAULTED + CONTRACT_SETTLED.
    event_types = {row["event_type"].lower() for row in _event_rows(default_cid)}
    assert any("defaulted" in t for t in event_types)
    assert any("settled" in t for t in event_types)

    # -- invalid arguments / non-applicable actions ----------------------------
    with pytest.raises(ValueError, match="rule_id only applies"):
        simulate_contract_rule_choice(
            ok_cid, observer="user:g", actor_id="user:g", action="settle", rule_id="r1"
        )
    with pytest.raises(ValueError, match="unsupported action"):
        simulate_contract_rule_choice(
            ok_cid, observer="user:g", actor_id="user:g", action="activate"
        )
    with pytest.raises(ValueError, match="invalid as_of"):
        simulate_contract_rule_choice(
            ok_cid, observer="user:g", actor_id="user:g", as_of="not-a-date"
        )

    # A contract with only rules cannot be manually settled via top-level transfers.
    _seed("user:r_g", 10000.0)
    _seed("user:r_h", 10000.0)
    rules_only = _create(
        service,
        title="rules only",
        parties=["user:r_g", "user:r_h"],
        required_signers=["user:r_g", "user:r_h"],
        creator="user:r_g",
        rules=[_rule("r_only", [_transfer("user:r_g", "user:r_h", 10.0)])],
    )
    no_transfers = simulate_contract_rule_choice(
        rules_only, observer="user:r_g", actor_id="user:r_g", action="settle"
    )
    assert no_transfers["status"] == "not_feasible"
    assert no_transfers["feasibility"]["code"] == "contract_transfers_missing"
    # A settle-style contract has no rules to run.
    no_rules = simulate_contract_rule_choice(
        ok_cid, observer="user:g", actor_id="user:g", action="run_rules"
    )
    # ok_cid is already SETTLED at this point, so terminal status wins.
    assert no_rules["status"] == "not_feasible"
    assert no_rules["feasibility"]["code"] == "contract_not_active"

def test_payer_owner_sees_private_reads_while_counterparty_is_redacted(env):
    world_a = _two_worlds_payee_view(env, payer_cash=13750.0)
    world_b = _two_worlds_payee_view(env, payer_cash=28750.0)

    for world, cash in ((world_a, 13750.0), (world_b, 28750.0)):
        payee = world["payee"]
        payer = world["payer"]
        assert payee["status"] == "ok" and payer["status"] == "ok"
        assert payee["hypothetical"]["projected_contract_status"] == "SETTLED"
        assert payee["hypothetical"]["predicted_cash_total"] == pytest.approx(3000.0)
        assert payee["hypothetical"]["predicted_entries"][0]["quantity"] == pytest.approx(3000.0)
        payee_expl = payee["hypothetical"]["outcomes"][0]["explanation"]
        payer_expl = payer["hypothetical"]["outcomes"][0]["explanation"]

        # Payer owner: real private read / availability / formula value.
        assert payer_expl["condition"]["result"] is True
        assert payer_expl["condition"]["readings"][0]["value"] == pytest.approx(cash)
        assert payer_expl["formula"]["cash_total"] == pytest.approx(3000.0)
        payer_avail = payer_expl["transfer_evidence"]["availability"][0]
        assert payer_avail["available"] == pytest.approx(cash)
        assert payer_avail["reason"] == "ok"
        assert payer_expl["coverage"].get("redacted") is not True

        # Counterparty: overall result stays; private reads/availability/
        # formula-derived values are withheld, not replaced by guessed numbers.
        assert payee_expl["execution"]["executed"] is True
        assert payee_expl["actual"]["state"] == "paid"
        assert payee_expl["actual"]["cash_total"] == pytest.approx(3000.0)
        assert payee_expl["actual"]["legs"][0]["from"] == "user:payer"
        assert payee_expl["actual"]["legs"][0]["to"] == "user:payee"
        assert payee_expl["claims"]["can_claim_money_arrived"] is True
        reading = payee_expl["condition"]["readings"][0]
        assert reading["ref"] == "cash:user:payer"
        assert reading["value"] is None
        assert reading["value_status"] == "insufficient_permission"
        assert reading["redacted"] is True
        assert payee_expl["condition"]["recorded_reads"][0]["value"] is None
        assert payee_expl["condition"]["comparisons"][0]["result"] is None
        assert payee_expl["formula"]["cash_total"] is None
        assert payee_expl["formula"]["legs"][0]["formula_quantity"] is None
        assert payee_expl["transfer_evidence"]["availability"][0]["available"] is None
        assert payee_expl["transfer_evidence"]["availability"][0]["reason"] == "insufficient_permission"
        assert payee_expl["transfer_evidence"]["availability"][0]["redacted"] is True
        assert payee_expl["coverage"]["redacted"] is True
        assert payee["hypothetical"]["claims_if_simulated"]["can_claim_money_arrived"] is True
        # The counterparty cannot read the payer's raw cash anywhere.
        assert str(int(cash)) not in _blob(payee)
        assert "insufficient_cash" not in _blob(payee)

    # Two worlds differing only in withheld payer cash look identical to the
    # counterparty; the payer owner (and only the owner) can tell them apart.
    assert _normalise_ids(world_a["payee"]) == _normalise_ids(world_b["payee"])
    assert _normalise_ids(world_a["payer"]) != _normalise_ids(world_b["payer"])
    assert world_a["payer"]["hypothetical"]["outcomes"][0]["explanation"]["condition"]["readings"][0]["value"] == pytest.approx(13750.0)
    assert world_b["payer"]["hypothetical"]["outcomes"][0]["explanation"]["condition"]["readings"][0]["value"] == pytest.approx(28750.0)

    # Stranger and non-existent targets share one generic denial (no oracle).
    # Room B's formal state is untouched by all reads above.
    assert _fingerprint() == world_b["before_fp"]
    cid_a = world_a["cid"]
    with env.use(world_a["room"]):
        denied_other = simulate_contract_rule_choice(
            cid_a, observer="user:stranger", actor_id="user:stranger"
        )
        denied_missing = simulate_contract_rule_choice(
            str(uuid4()), observer="user:stranger", actor_id="user:stranger"
        )
        assert denied_other["status"] == "denied"
        # Same observer + same arguments -> identical body for existing and
        # non-existent targets: the refusal cannot be used as an oracle.
        assert denied_other == denied_missing
        for secret in (cid_a, "user:payer", "user:payee", "3000", "13750", "private reading world"):
            assert secret not in _blob(denied_other)
        # Public / empty observers are also refused generically.
        for observer in ("public", ""):
            denied = simulate_contract_rule_choice(
                cid_a, observer=observer, actor_id="user:stranger"
            )
            assert denied["status"] == "denied"
            for secret in (cid_a, "user:payer", "user:payee", "3000", "13750", "private reading world"):
                assert secret not in _blob(denied)
        assert _fingerprint() == world_a["before_fp"]

        # Repeat reads are stable and still side-effect free.
        again_a = simulate_contract_rule_choice(
            cid_a, observer="user:payee", actor_id="user:payer"
        )
        assert again_a == world_a["payee"]
        assert _fingerprint() == world_a["before_fp"]
    _assert_no_temp_left(env)

def test_right_lock_and_expiry_cause_atomic_default_with_reason_redaction(env):
    room = env.new_room()
    env.set_time(T0)
    _seed("user:holder", 13750.0)
    _seed("user:buyer", 28750.0)
    service = _service()
    rights_service.issue_credential(
        credential_id="right:slot",
        kind="TRANSFERABLE_RIGHT",
        issuer_id="user:buyer",
        holder_id="user:holder",
        subject_id="slot:one",
        event_id="issue:slot",
        expires_at=datetime.fromisoformat(T0) + timedelta(hours=4),
        now=T0,
    )
    rights_service.lock_credential(
        credential_id="right:slot",
        holder_id="user:holder",
        locked_by="user:holder",
        expected_version=1,
        event_id="lock:slot",
        now=T0,
    )
    # Atomic CASH + RIGHT exchange: if the right is locked, neither leg moves.
    cid = _create(
        service,
        title="atomic cash-right swap",
        parties=["user:holder", "user:buyer"],
        required_signers=["user:holder", "user:buyer"],
        creator="user:holder",
        rules=[
            _rule(
                "r_swap",
                [
                    _transfer("user:buyer", "user:holder", 100.0),
                    _transfer("user:holder", "user:buyer", 1.0, asset_type="RIGHT", symbol="right:slot"),
                ],
            )
        ],
        default_policy=ALL_OR_NOTHING,
        trigger_policy={"run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"}},
    )
    before_fp = _fingerprint()
    holder_result = simulate_contract_rule_choice(
        cid, observer="user:holder", actor_id="user:holder"
    )
    assert holder_result["status"] == "ok"
    assert _fingerprint() == before_fp
    holder_outcome = holder_result["hypothetical"]["outcomes"][0]
    assert holder_outcome["execution_state"] == "executed_defaulted_zero_paid"
    assert holder_result["hypothetical"]["projected_contract_status"] == "DEFAULTED"
    assert holder_result["hypothetical"]["predicted_entries"] == []
    assert holder_result["hypothetical"]["predicted_right_transfer_count"] == 0
    holder_expl = holder_outcome["explanation"]
    availability = {item["from"]: item for item in holder_expl["transfer_evidence"]["availability"]}
    assert availability["user:holder"]["available"] == pytest.approx(0.0)
    assert availability["user:holder"]["reason"] == "right_locked"
    assert availability["user:buyer"]["available"] is None
    assert availability["user:buyer"]["reason"] == "insufficient_permission"
    assert "right_locked" in holder_expl["default_evidence"]["reason_codes"]
    assert holder_expl["formula"]["fill_ratio"] == pytest.approx(0.0)
    assert holder_expl["actual"]["state"] == "executed_zero_paid"
    assert holder_expl["rights"]["transfers"] == []
    _assert_clean_formal_state(
        env,
        before_fp,
        cid,
        cash={"user:holder": 13750.0, "user:buyer": 28750.0},
    )
    # The right row was not mutated or lazily unlocked by the trial.
    right_row = get_right_row("right:slot")
    assert right_row is not None
    assert str(right_row["status"]) == "LOCKED"
    assert int(right_row["version"]) == 2

    # Buyer (counterparty): sees the overall default and its own cash
    # availability, but not the holder's right status/reason or cash value.
    buyer_result = simulate_contract_rule_choice(
        cid, observer="user:buyer", actor_id="user:holder"
    )
    assert buyer_result["status"] == "ok"
    buyer_expl = buyer_result["hypothetical"]["outcomes"][0]["explanation"]
    buyer_avail = {item["from"]: item for item in buyer_expl["transfer_evidence"]["availability"]}
    assert buyer_avail["user:buyer"]["available"] == pytest.approx(28750.0)
    assert buyer_avail["user:buyer"]["reason"] == "ok"
    assert buyer_avail["user:holder"]["available"] is None
    assert buyer_avail["user:holder"]["reason"] == "insufficient_permission"
    assert buyer_expl["default_evidence"]["reason_codes"] == ["insufficient_permission"]
    assert "right_locked" not in _blob(buyer_result)
    assert "13750" not in _blob(buyer_result)
    assert buyer_result["hypothetical"]["predicted_entries"] == []
    assert _fingerprint() == before_fp

    # Real execution matches the trial and still moves nothing.
    service.run_rules(contract_id=cid, actor_id="user:holder")
    real = _real_rule_explanation(cid, "user:holder", "r_swap")
    assert _semantic_explanation(holder_expl) == _semantic_explanation(real)
    assert get_contract_record(cid).status == "DEFAULTED"
    assert get_snapshot("user:holder").cash == pytest.approx(13750.0)
    assert get_snapshot("user:buyer").cash == pytest.approx(28750.0)
    assert _ledger_rows() == []
    assert str(get_right_row("right:slot")["status"]) == "LOCKED"

    # -- expired right: reason is right_expired, still atomic zero payout ------
    _seed("user:holder2", 10000.0)
    _seed("user:buyer2", 10000.0)
    rights_service.issue_credential(
        credential_id="right:slot2",
        kind="TRANSFERABLE_RIGHT",
        issuer_id="user:buyer2",
        holder_id="user:holder2",
        subject_id="slot:two",
        event_id="issue:slot2",
        expires_at=datetime.fromisoformat(T0) + timedelta(hours=1),
        now=T0,
    )
    cid2 = _create(
        service,
        title="expiring right swap",
        parties=["user:holder2", "user:buyer2"],
        required_signers=["user:holder2", "user:buyer2"],
        creator="user:holder2",
        rules=[
            _rule(
                "r_swap2",
                [
                    _transfer("user:buyer2", "user:holder2", 100.0),
                    _transfer("user:holder2", "user:buyer2", 1.0, asset_type="RIGHT", symbol="right:slot2"),
                ],
            )
        ],
        default_policy=ALL_OR_NOTHING,
        trigger_policy={"run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"}},
    )
    before_expiry_fp = _fingerprint()
    env.set_time(T1)  # exactly at expires_at -> expired at simulation instant
    expired = simulate_contract_rule_choice(
        cid2, observer="user:holder2", actor_id="user:holder2"
    )
    assert expired["status"] == "ok"
    # Expiry is a read-only projection: the persisted right row is untouched and
    # the formal DB is unchanged by the trial.
    assert _fingerprint() == before_expiry_fp
    assert str(get_right_row("right:slot2")["status"]) == "ACTIVE"
    expiry_expl = expired["hypothetical"]["outcomes"][0]["explanation"]
    expiry_availability = {
        item["from"]: item for item in expiry_expl["transfer_evidence"]["availability"]
    }
    assert expiry_availability["user:holder2"]["reason"] == "right_expired"
    assert "right_expired" in expiry_expl["default_evidence"]["reason_codes"]
    assert expired["hypothetical"]["predicted_entries"] == []
    assert _event_rows(cid2, "rule_executed") == []
    assert _ledger_rows() == []

    service.run_rules(contract_id=cid2, actor_id="user:holder2")
    real_expiry = _real_rule_explanation(cid2, "user:holder2", "r_swap2")
    assert _semantic_explanation(expiry_expl) == _semantic_explanation(real_expiry)
    assert get_contract_record(cid2).status == "DEFAULTED"
    assert get_snapshot("user:holder2").cash == pytest.approx(10000.0)
    assert get_snapshot("user:buyer2").cash == pytest.approx(10000.0)
    _assert_no_temp_left(env)

def test_rule_id_selects_primary_but_all_due_rules_run_and_default_stops_loop(env):
    room = env.new_room()
    env.set_time(T0)
    _seed("user:payer", 10000.0)
    _seed("user:payee", 0.0)
    _seed("user:other", 0.0)
    _seed("user:m1", 10000.0)
    _seed("user:m2", 0.0)
    service = _service()

    # Both due rules execute in one run_rules call. rule_id only selects the
    # primary explanation; the projected entries/changes cover all outcomes.
    multi = _create(
        service,
        title="two due rules",
        parties=["user:payer", "user:payee", "user:other"],
        required_signers=["user:payer", "user:payee", "user:other"],
        creator="user:payer",
        rules=[
            _rule("r_one", [_transfer("user:payer", "user:payee", 100.0)]),
            _rule("r_two", [_transfer("user:payer", "user:other", 200.0)]),
        ],
        default_policy=ALL_OR_NOTHING,
        trigger_policy={"run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"}},
    )
    before_fp = _fingerprint()
    result = simulate_contract_rule_choice(
        multi, observer="user:payer", actor_id="user:payer", rule_id="r_two"
    )
    assert result["status"] == "ok"
    assert _fingerprint() == before_fp
    hyp = result["hypothetical"]
    assert [o["rule_id"] for o in hyp["outcomes"]] == ["r_one", "r_two"]
    assert all(o["execution_state"] == "executed_paid" for o in hyp["outcomes"])
    assert hyp["selection"]["rule_id"] == "r_two"
    assert "run_rules still simulated all due rules" in hyp["selection"]["note"]
    assert len(hyp["predicted_entries"]) == 2
    assert sorted(e["rule_id"] for e in hyp["predicted_entries"]) == ["r_one", "r_two"]
    assert hyp["projected_contract_status"] == "SETTLED"
    assert hyp["projected_rule_runs"] == {"r_one": 1, "r_two": 1}
    assert hyp["predicted_cash_total"] == pytest.approx(300.0)
    # With rule_id="r_two", the primary explanation is r_two.
    assert hyp["outcomes"][1]["rule_id"] == "r_two"
    assert hyp["outcomes"][1]["explanation"]["execution"]["rule_id"] == "r_two"
    assert result["formal"]["rule_runs"] == {}
    _assert_clean_formal_state(
        env,
        before_fp,
        multi,
        cash={"user:payer": 10000.0, "user:payee": 0.0, "user:other": 0.0, "user:m1": 10000.0, "user:m2": 0.0},
    )

    # Unknown selector is refused before any engine action.
    unknown_rule = simulate_contract_rule_choice(
        multi, observer="user:payer", actor_id="user:payer", rule_id="r_missing"
    )
    assert unknown_rule["status"] == "not_feasible"
    assert unknown_rule["feasibility"]["code"] == "rule_not_found"
    assert _fingerprint() == before_fp

    service.run_rules(contract_id=multi, actor_id="user:payer")
    for rule_id in ("r_one", "r_two"):
        real = _real_rule_explanation(multi, "user:payer", rule_id)
        hyp_outcome = next(o for o in hyp["outcomes"] if o["rule_id"] == rule_id)
        assert _semantic_explanation(hyp_outcome["explanation"]) == _semantic_explanation(real)
    assert get_contract_record(multi).status == "SETTLED"
    assert get_snapshot("user:payer").cash == pytest.approx(9700.0)
    assert get_snapshot("user:payee").cash == pytest.approx(100.0)
    assert get_snapshot("user:other").cash == pytest.approx(200.0)

    # First rule defaults (partial fill) -> the second rule is never reached.
    partial_default = _create(
        service,
        title="multi rule default",
        parties=["user:m1", "user:m2"],
        required_signers=["user:m1", "user:m2"],
        creator="user:m1",
        rules=[
            _rule("r_first", [_transfer("user:m1", "user:m2", 15000.0)]),
            _rule("r_second", [_transfer("user:m1", "user:m2", 10.0)]),
        ],
        trigger_policy={"run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"}},
    )
    before_default_fp = _fingerprint()
    default_result = simulate_contract_rule_choice(
        partial_default, observer="user:m1", actor_id="user:m1"
    )
    assert default_result["status"] == "ok"
    assert _fingerprint() == before_default_fp
    outcomes = default_result["hypothetical"]["outcomes"]
    assert [(o["rule_id"], o["execution_state"], o["receipt_written"]) for o in outcomes] == [
        ("r_first", "executed_defaulted_partial", True),
        ("r_second", "not_reached", False),
    ]
    assert default_result["hypothetical"]["projected_contract_status"] == "DEFAULTED"
    assert default_result["hypothetical"]["projected_rule_runs"] == {"r_first": 1}
    assert len(default_result["hypothetical"]["predicted_entries"]) == 1
    assert default_result["hypothetical"]["predicted_cash_total"] == pytest.approx(10000.0)
    assert default_result["hypothetical"]["outcomes"][1]["explanation"] is None
    _assert_clean_formal_state(
        env,
        before_default_fp,
        partial_default,
        cash={"user:m1": 10000.0, "user:m2": 0.0},
    )
    service.run_rules(contract_id=partial_default, actor_id="user:m1")
    assert get_contract_record(partial_default).status == "DEFAULTED"
    assert get_snapshot("user:m1").cash == pytest.approx(0.0)
    assert get_snapshot("user:m2").cash == pytest.approx(10000.0)
    assert len(_event_rows(partial_default, "rule_executed")) == 1
    assert _event_rows(partial_default, "rule_executed")[0]["payload"]["rule_id"] == "r_first"
    _assert_no_temp_left(env)

def test_successful_atomic_cash_right_transfer_projects_rights_and_matches_real(env):
    room = env.new_room()
    env.set_time(T0)
    _seed("user:holder", 13750.0)
    _seed("user:buyer", 28750.0)
    service = _service()
    rights_service.issue_credential(
        credential_id="right:slot3",
        kind="TRANSFERABLE_RIGHT",
        issuer_id="user:buyer",
        holder_id="user:holder",
        subject_id="slot:three",
        event_id="issue:slot3",
        expires_at=datetime.fromisoformat(T0) + timedelta(hours=4),
        now=T0,
    )
    cid = _create(
        service,
        title="atomic cash-right success",
        parties=["user:holder", "user:buyer"],
        required_signers=["user:holder", "user:buyer"],
        creator="user:holder",
        rules=[
            _rule(
                "r_swap",
                [
                    _transfer("user:buyer", "user:holder", 100.0),
                    _transfer("user:holder", "user:buyer", 1.0, asset_type="RIGHT", symbol="right:slot3"),
                ],
            )
        ],
        default_policy=ALL_OR_NOTHING,
        trigger_policy={"run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"}},
    )
    before_fp = _fingerprint()
    result = simulate_contract_rule_choice(cid, observer="user:holder", actor_id="user:holder")
    assert result["status"] == "ok"
    assert _fingerprint() == before_fp
    # Rights issuance is part of the snapshot; nothing was transferred or
    # expired by the trial.
    right_row = get_right_row("right:slot3")
    assert str(right_row["holder_id"]) == "user:holder"
    assert str(right_row["status"]) == "ACTIVE"
    assert int(right_row["version"]) == 1

    hyp = result["hypothetical"]
    assert hyp["projected_contract_status"] == "SETTLED"
    outcome = hyp["outcomes"][0]
    assert outcome["execution_state"] == "executed_paid"
    assert sorted(
        (e["from"], e["to"], e["asset_type"], e["symbol"], e["quantity"])
        for e in hyp["predicted_entries"]
    ) == [
        ("user:buyer", "user:holder", "CASH", "CASH", 100.0),
        ("user:holder", "user:buyer", "RIGHT", "right:slot3", 1.0),
    ]
    changes = {
        (c["account"], c["asset_type"], c["symbol"]): c["delta"]
        for c in hyp["predicted_changes"]
    }
    assert changes == {
        ("user:buyer", "CASH", "CASH"): -100.0,
        ("user:buyer", "RIGHT", "right:slot3"): 1.0,
        ("user:holder", "CASH", "CASH"): 100.0,
        ("user:holder", "RIGHT", "right:slot3"): -1.0,
    }
    assert hyp["predicted_right_transfer_count"] == 1
    right_transfer = hyp["predicted_right_transfers"][0]
    assert right_transfer["credential_id"] == "right:slot3"
    assert right_transfer["event_type"] == "TRANSFERRED"
    assert right_transfer["before"]["holder"] == "user:holder"
    assert right_transfer["after"]["holder"] == "user:buyer"
    assert right_transfer["after"]["version"] == 2
    assert right_transfer["before_after_reconciled"] is True
    assert right_transfer["is_hypothetical"] is True
    # Simulation-local right-event IDs are replaced by deterministic tokens.
    assert "hyp-right-event-1" in _blob(hyp)
    allowed_formal_ids = {cid} | {row["event_id"] for row in _event_rows(cid)}
    assert set(UUID_RE.findall(_blob(hyp))) <= allowed_formal_ids
    hyp_expl = outcome["explanation"]
    assert hyp_expl["rights"]["transfers"][0]["after"]["holder"] == "user:buyer"
    assert hyp_expl["claims"]["can_claim_rights_transferred"] is True
    assert hyp_expl["actual"]["state"] == "paid"
    _assert_clean_formal_state(
        env, before_fp, cid, cash={"user:holder": 13750.0, "user:buyer": 28750.0}
    )

    service.run_rules(contract_id=cid, actor_id="user:holder")
    real = _real_rule_explanation(cid, "user:holder", "r_swap")
    assert _semantic_explanation(hyp_expl) == _semantic_explanation(real)
    assert get_contract_record(cid).status == "SETTLED"
    assert get_snapshot("user:holder").cash == pytest.approx(13850.0)
    assert get_snapshot("user:buyer").cash == pytest.approx(28650.0)
    right_after = get_right_row("right:slot3")
    assert str(right_after["holder_id"]) == "user:buyer"
    assert str(right_after["status"]) == "ACTIVE"
    assert int(right_after["version"]) == 2
    real_ledger = _ledger_rows(_event_rows(cid, "rule_executed")[0]["payload"]["settlement_event_id"])
    assert sorted(
        (row["account_id"], row["asset_type"], row["symbol"], row["delta"]) for row in real_ledger
    ) == sorted(
        [(e["from"], e["asset_type"], e["symbol"], -e["quantity"]) for e in hyp["predicted_entries"]]
        + [(e["to"], e["asset_type"], e["symbol"], e["quantity"]) for e in hyp["predicted_entries"]]
    )
    _assert_no_temp_left(env)
