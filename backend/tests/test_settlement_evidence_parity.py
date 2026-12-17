"""P2 core parity: manual settle evidence, run_rules parity, periods/completion.

Companion file ``test_settlement_evidence_boundaries.py`` covers clause-version
tampering, old-archive degradation and observer-scoped minimal disclosure.
Shared helpers live in ``settlement_evidence_support.py``.

Every test uses a real isolated SQLite room (``tmp_path`` + ``room_id_var``),
the real ``ContractService``, real ledger/rights helpers and the real
explanation services.  No model, network or default database is used.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
TESTS = Path(__file__).resolve().parent
for _path in (SRC, TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from ifrontier.infra.sqlite.contracts import get_contract as get_contract_row  # noqa: E402
from ifrontier.infra.sqlite.ledger import create_account  # noqa: E402
from ifrontier.services.contracts import ContractService  # noqa: E402
from ifrontier.services.economic_explain import (  # noqa: E402
    explain_contract,
    explain_contract_execution,
    explain_settlement_event,
)
from settlement_evidence_support import (  # noqa: E402
    T0,
    T1,
    T2,
    _FailOnRuleExecutedEventStore,
    _blob,
    _cash,
    _create_contract,
    _defaulted_events,
    _events,
    _fingerprint,
    _issue_right,
    _ledger_rows,
    _manual_contract,
    _norm_accounts,
    _right_row,
    _rule,
    _rule_contract,
    _rule_events,
    _service,
    _settled_events,
    _sha_terms,
    _transfer,
    env,
)


# ---------------------------------------------------------------------------
# 1. Manual settle: full CASH/RIGHT with recorded evidence and once-only sums
# ---------------------------------------------------------------------------


def test_manual_settle_cash_right_records_evidence_and_aggregates_once(env):
    room = env.new_room()
    env.set_time(T0)
    create_account("user:payer", owner_type="user", initial_cash=1000.0)
    create_account("user:payee", owner_type="user", initial_cash=0.0)
    _issue_right("right:slot-manual", holder_id="user:payer")
    service = _service()
    transfers = [
        _transfer("user:payer", "user:payee", 100.0),
        _transfer("user:payer", "user:payee", 1.0, asset_type="RIGHT", symbol="right:slot-manual"),
    ]
    cid = _manual_contract(
        service,
        transfers=transfers,
        parties=["user:payer", "user:payee"],
        required_signers=["user:payer", "user:payee"],
        creator="user:payer",
    )
    terms = json.loads(get_contract_row(cid).terms_json)
    assert terms == {"transfers": transfers}

    service.settle_contract(contract_id=cid, actor_id="user:payer")

    # Ledger / right / status outcomes match the pre-existing manual engine.
    assert _cash("user:payer") == pytest.approx(900.0)
    assert _cash("user:payee") == pytest.approx(100.0)
    assert get_contract_row(cid).status == "SETTLED"
    right = _right_row("right:slot-manual")
    assert right["holder_id"] == "user:payee" and int(right["version"]) == 2
    assert _defaulted_events(cid) == []
    settled = _settled_events(cid)
    assert len(settled) == 1
    payload = settled[0]["payload"]
    sid = payload["settlement_event_id"]
    assert sid
    assert payload["terms_digest"] == _sha_terms(terms)
    assert payload["terms_rules_count"] == 0
    assert payload["runs_before"] is None and payload["runs_after"] is None
    assert payload["completes_contract"] is True
    # Only the digest/count is recorded; the terms body is not copied to events.
    assert "terms" not in payload

    # Evidence uses the same parse_transfers(traces=...) + default diagnostics.
    te = payload["transfer_evidence"]
    assert te["quantity_reads"] == [
        {"index": 0, "quantity": 100.0, "reads": []},
        {"index": 1, "quantity": 1.0, "reads": []},
    ]
    assert te["min_fill_ratio"] == pytest.approx(0.0)
    assert te["raw_global_ratio"] == pytest.approx(1.0)
    assert te["global_ratio"] == pytest.approx(1.0)
    assert te["fill_ratio"] == pytest.approx(1.0)
    assert te["right_indivisible"] is True
    assert te["shortfall_by_from"] == {}
    assert te["scaled_legs"] == [
        {
            "from": "user:payer",
            "to": "user:payee",
            "asset_type": "CASH",
            "symbol": "CASH",
            "quantity": 100.0,
        },
        {
            "from": "user:payer",
            "to": "user:payee",
            "asset_type": "RIGHT",
            "symbol": "right:slot-manual",
            "quantity": 1.0,
        },
    ]
    availability = {(item["from"], item["asset_type"], item["symbol"]): item for item in te["availability"]}
    assert availability[("user:payer", "CASH", "CASH")]["required"] == pytest.approx(100.0)
    assert availability[("user:payer", "CASH", "CASH")]["available"] == pytest.approx(1000.0)
    assert availability[("user:payer", "CASH", "CASH")]["reason"] == "ok"
    assert availability[("user:payer", "RIGHT", "right:slot-manual")]["required"] == pytest.approx(1.0)
    assert availability[("user:payer", "RIGHT", "right:slot-manual")]["available"] == pytest.approx(1.0)
    assert availability[("user:payer", "RIGHT", "right:slot-manual")]["reason"] == "ok"

    # Ledger legs for this settlement id: 2 legs -> 4 entries, summed once.
    entries = _ledger_rows(sid)
    assert sorted((row["account_id"], row["asset_type"], row["symbol"], round(row["delta"], 6)) for row in entries) == sorted(
        [
            ("user:payer", "CASH", "CASH", -100.0),
            ("user:payee", "CASH", "CASH", 100.0),
            ("user:payer", "RIGHT", "right:slot-manual", -1.0),
            ("user:payee", "RIGHT", "right:slot-manual", 1.0),
        ]
    )

    before = _fingerprint()
    payer = explain_contract_execution(cid, observer="user:payer", settlement_event_id=sid)
    assert payer["status"] == "ok"
    assert payer["selection"]["kind"] == "manual_settlement"
    assert payer["execution"]["kind"] == "manual_settle"
    assert payer["execution"]["runs_before"] is None
    assert payer["execution"]["runs_after"] is None
    # Manual settlement has no rule condition: never fabricate one.
    assert payer["condition"]["expression_status"] == "not_applicable"
    assert payer["condition"]["result"] is None
    assert payer["condition"]["readings"] == []
    assert payer["condition"]["evidence_status"] == "not_applicable"
    # Formula/actual come from the recorded evidence instead of execution_path.
    assert payer["formula"]["status"] == "known"
    assert payer["formula"]["source"] == "transfer_evidence"
    assert payer["formula"]["cash_total"] == pytest.approx(100.0)
    assert payer["actual"]["state"] == "paid"
    assert payer["actual"]["cash_total"] == pytest.approx(100.0)
    assert payer["actual"]["leg_count"] == 2
    assert payer["actual"]["transfer_evidence_present"] is True
    assert payer["actual"]["scaled_legs_ledger_matches"] is True
    assert payer["transfer_evidence"]["present"] is True
    assert payer["transfer_evidence"]["source"] == "contract.settled.transfer_evidence"
    assert payer["transfer_evidence"]["fill_ratio"] == pytest.approx(1.0)
    assert payer["transfer_evidence"]["scaled_ledger_reconciliation"]["matches"] is True
    assert payer["settlement"]["settled"] is True and payer["settlement"]["defaulted"] is False
    assert payer["claims"]["can_claim_money_arrived"] is True
    assert payer["claims"]["can_claim_rights_transferred"] is True
    assert payer["coverage"]["complete"] is True
    assert payer["coverage"]["full_historical_evidence"] is True
    assert payer["coverage"]["degraded"] is False
    assert "transfer_evidence_not_recorded" not in {item["code"] for item in payer["unknowns"]}
    # Clause binding and completion basis.
    assert payer["terms"]["status"] == "proven"
    assert payer["terms"]["verified"] is True
    assert payer["terms"]["binding_status"] == "verified"
    assert payer["terms_binding"]["status"] == "verified"
    assert payer["terms_binding"]["verified"] is True
    assert "digests" not in payer["terms_binding"]
    assert payer["completion"]["kind"] == "manual_settlement"
    assert payer["completion"]["status"] == "verified"
    identity = payer["completion"]["settlement_identity"]
    assert identity["settlement_event_id"] == sid
    assert identity["single_identity_per_receipt"] is True
    assert identity["rule_runs"] is False
    assert payer["completion"]["runs"]["status"] == "not_applicable_no_rule_runs"
    assert payer["completion"]["runs"]["recorded"] == {"runs_before": None, "runs_after": None}
    assert payer["completion"]["completes_contract"]["recorded"] is True
    assert payer["completion"]["completes_contract"]["derived"] is True
    assert payer["completion"]["completes_contract"]["consistent"] is True
    assert payer["completion"]["runs"]["consistent"] is None

    # explain_settlement_event by the same settlement id resolves to the same
    # receipt; contract-level aggregation counts the multi-leg settlement once.
    by_sid = explain_settlement_event(sid, observer="user:payer")
    assert by_sid["target"]["settlement_event_id"] == sid
    assert by_sid["actual"]["cash_total"] == pytest.approx(100.0)
    assert by_sid["actual"]["leg_count"] == 2
    assert by_sid["formula"]["cash_total"] == pytest.approx(100.0)
    contract_view = explain_contract(cid, observer="user:payer")
    assert contract_view["attempt_count"] == 1
    assert contract_view["executed_count"] == 1
    assert contract_view["actual_totals"]["cash_total"] == pytest.approx(100.0)
    assert contract_view["executions"][0]["actual"]["cash_total"] == pytest.approx(100.0)
    assert contract_view["executions"][0]["actual"]["leg_count"] == 2
    assert contract_view["claims"]["can_claim_money_arrived"] is True
    assert contract_view["claims"]["can_claim_rights_transferred"] is True
    assert contract_view["coverage"]["complete"] is True
    assert any(
        item["account"] == "user:payee" and item["asset_type"] == "CASH" and item["delta"] == pytest.approx(100.0)
        for item in contract_view["net_changes"]
    )

    # Repeated explanation is stable and read-only.
    assert explain_contract_execution(cid, observer="user:payer", settlement_event_id=sid) == payer
    assert explain_settlement_event(sid, observer="user:payer") == by_sid
    assert _fingerprint() == before

    # Retrying manual settlement is a silent no-op: no second payment/event,
    # and repeated explanation never sums the same settlement twice.
    events_after_first = _events(cid)
    ledger_after_first = _ledger_rows()
    service.settle_contract(contract_id=cid, actor_id="user:payer")
    assert _events(cid) == events_after_first
    assert _ledger_rows() == ledger_after_first
    assert _cash("user:payer") == pytest.approx(900.0)
    assert _cash("user:payee") == pytest.approx(100.0)
    after_retry = explain_contract_execution(cid, observer="user:payer", settlement_event_id=sid)
    assert after_retry["actual"]["cash_total"] == pytest.approx(100.0)
    assert after_retry["actual"]["leg_count"] == 2
    assert explain_contract(cid, observer="user:payer")["actual_totals"]["cash_total"] == pytest.approx(100.0)
    assert _fingerprint()["cash"] == before["cash"]


# ---------------------------------------------------------------------------
# 2. Manual settle: partial fill, zero payment, dynamic quantity, RIGHT failure
# ---------------------------------------------------------------------------


def test_manual_settle_partial_zero_dynamic_and_right_availability(env):
    # --- (a) Partial fill: 6 available against 10 with min_fill_ratio=0.5 -----
    env.new_room()
    env.set_time(T0)
    create_account("user:payer", owner_type="user", initial_cash=6.0)
    create_account("user:payee", owner_type="user", initial_cash=0.0)
    service = _service()
    cid = _manual_contract(
        service,
        transfers=[_transfer("user:payer", "user:payee", 10.0)],
        parties=["user:payer", "user:payee"],
        required_signers=["user:payer", "user:payee"],
        creator="user:payer",
        default_policy={"params": {"min_fill_ratio": 0.5}},
    )
    service.settle_contract(contract_id=cid, actor_id="user:payer")

    assert get_contract_row(cid).status == "DEFAULTED"
    assert _cash("user:payer") == pytest.approx(0.0)
    assert _cash("user:payee") == pytest.approx(6.0)
    defaulted = _defaulted_events(cid)
    settled = _settled_events(cid)
    assert len(defaulted) == 1 and len(settled) == 1
    d_payload = defaulted[0]["payload"]
    s_payload = settled[0]["payload"]
    assert d_payload["settlement_event_id"] == s_payload["settlement_event_id"]
    assert d_payload["fill_ratio"] == pytest.approx(0.6)
    assert d_payload["shortfall_by_from"] == {"user:payer": {"CASH:CASH": pytest.approx(4.0)}}
    for payload in (d_payload, s_payload):
        te = payload["transfer_evidence"]
        assert te["fill_ratio"] == pytest.approx(0.6)
        assert te["raw_global_ratio"] == pytest.approx(0.6)
        assert te["global_ratio"] == pytest.approx(0.6)
        assert te["min_fill_ratio"] == pytest.approx(0.5)
        assert te["shortfall_by_from"] == {"user:payer": {"CASH:CASH": pytest.approx(4.0)}}
        assert te["scaled_legs"] == [
            {
                "from": "user:payer",
                "to": "user:payee",
                "asset_type": "CASH",
                "symbol": "CASH",
                "quantity": pytest.approx(6.0),
            }
        ]
        assert payload["completes_contract"] is False
        assert payload["terms_digest"] == _sha_terms(json.loads(get_contract_row(cid).terms_json))
        assert "terms" not in payload

    partial = explain_contract_execution(cid, observer="user:payer", settlement_event_id=s_payload["settlement_event_id"])
    assert partial["execution"]["execution_state"] == "executed_defaulted_partial"
    assert partial["settlement"]["defaulted"] is True and partial["settlement"]["settled"] is False
    assert partial["formula"]["source"] == "transfer_evidence"
    assert partial["formula"]["status"] == "known"
    assert partial["formula"]["cash_total"] == pytest.approx(10.0)
    assert partial["actual"]["state"] == "paid"
    assert partial["actual"]["cash_total"] == pytest.approx(6.0)
    assert partial["actual"]["scaled_legs_ledger_matches"] is True
    assert partial["formula"]["shortfall_vs_actual"]["cash_total"] == pytest.approx(4.0)
    assert partial["transfer_evidence"]["scaled_legs"][0]["quantity"] == pytest.approx(6.0)
    default_evidence = partial["default_evidence"]
    assert default_evidence["present"] is True
    assert default_evidence["default_occurred"] is True
    assert default_evidence["reason_codes"] == ["insufficient_cash"]
    assert default_evidence["policy_causes"] == []
    assert default_evidence["reasons"][0]["required"] == pytest.approx(10.0)
    assert default_evidence["reasons"][0]["available"] == pytest.approx(6.0)
    assert partial["coverage"]["degraded"] is False
    assert partial["coverage"]["complete"] is True
    assert partial["completion"]["status"] == "verified"
    assert partial["completion"]["completes_contract"]["recorded"] is False
    assert partial["completion"]["completes_contract"]["derived"] is False
    assert partial["completion"]["completes_contract"]["basis"] == "manual_top_level_settlement_fill_ratio"
    assert "default_reason_not_recorded" not in {item["code"] for item in partial["unknowns"]}
    # The CONTRACT_DEFAULTED receipt carries the same evidence and can itself
    # be explained by execution_event_id (settlement_event_id prefers SETTLED).
    by_defaulted = explain_contract_execution(
        cid, observer="user:payer", execution_event_id=defaulted[0]["event_id"]
    )
    assert by_defaulted["selection"]["kind"] == "manual_settlement"
    assert by_defaulted["transfer_evidence"]["present"] is True
    assert by_defaulted["formula"]["cash_total"] == pytest.approx(10.0)
    assert by_defaulted["actual"]["cash_total"] == pytest.approx(6.0)
    assert by_defaulted["completion"]["status"] == "verified"

    # --- (b) Zero payment: 6 available against 10 with all-or-nothing ---------
    env.new_room()
    env.set_time(T0)
    create_account("user:payer", owner_type="user", initial_cash=6.0)
    create_account("user:payee", owner_type="user", initial_cash=0.0)
    service = _service()
    cid = _manual_contract(
        service,
        transfers=[_transfer("user:payer", "user:payee", 10.0)],
        parties=["user:payer", "user:payee"],
        required_signers=["user:payer", "user:payee"],
        creator="user:payer",
        default_policy={"params": {"min_fill_ratio": 1.0}},
    )
    service.settle_contract(contract_id=cid, actor_id="user:payer")

    assert get_contract_row(cid).status == "DEFAULTED"
    assert _cash("user:payer") == pytest.approx(6.0)
    assert _cash("user:payee") == pytest.approx(0.0)
    assert _ledger_rows() == []
    zero_settled = _settled_events(cid)
    zero_payload = zero_settled[0]["payload"]
    zero_te = zero_payload["transfer_evidence"]
    assert zero_te["fill_ratio"] == pytest.approx(0.0)
    assert zero_te["raw_global_ratio"] == pytest.approx(0.6)
    assert zero_te["global_ratio"] == pytest.approx(0.0)
    assert zero_te["min_fill_ratio"] == pytest.approx(1.0)
    assert zero_te["scaled_legs"] == []
    assert zero_te["shortfall_by_from"] == {"user:payer": {"CASH:CASH": pytest.approx(10.0)}}
    assert zero_payload["completes_contract"] is False

    zero = explain_contract_execution(cid, observer="user:payer", settlement_event_id=zero_payload["settlement_event_id"])
    assert zero["actual"]["state"] == "executed_zero_paid"
    assert zero["actual"]["proven_zero"] is True
    assert zero["actual"]["cash_total"] == 0.0
    assert zero["actual"]["legs"] == []
    assert zero["actual"]["scaled_legs_ledger_matches"] is True
    assert zero["execution"]["execution_state"] == "executed_defaulted_zero_paid"
    assert zero["formula"]["cash_total"] == pytest.approx(10.0)
    assert zero["formula"]["fill_ratio"] == pytest.approx(0.0)
    assert zero["default_evidence"]["present"] is True
    assert zero["default_evidence"]["reason_codes"] == ["insufficient_cash"]
    assert zero["default_evidence"]["policy_causes"] == ["min_fill_ratio"]
    assert "insufficient_cash" in zero["summary"]
    assert "min_fill_ratio" in zero["summary"]
    assert "不得据此认定任何款项已支付" in zero["summary"]
    assert "到账" not in zero["summary"]
    assert zero["coverage"]["full_historical_evidence"] is True
    assert zero["completion"]["status"] == "verified"
    assert zero["completion"]["completes_contract"]["recorded"] is False
    assert zero["completion"]["completes_contract"]["derived"] is False

    # --- (c) Dynamic quantity: parse_transfers records the real cash read -----
    env.new_room()
    env.set_time(T0)
    create_account("user:payer", owner_type="user", initial_cash=80.0)
    create_account("user:payee", owner_type="user", initial_cash=0.0)
    service = _service()
    dynamic_qty = {"expr": {"op": "min", "args": [50, {"var": "cash:user:payer"}]}}
    cid = _manual_contract(
        service,
        transfers=[_transfer("user:payer", "user:payee", dynamic_qty)],
        parties=["user:payer", "user:payee"],
        required_signers=["user:payer", "user:payee"],
        creator="user:payer",
    )
    service.settle_contract(contract_id=cid, actor_id="user:payer")

    assert _cash("user:payer") == pytest.approx(30.0)
    assert _cash("user:payee") == pytest.approx(50.0)
    dyn_settled = _settled_events(cid)
    dyn_payload = dyn_settled[0]["payload"]
    dyn_te = dyn_payload["transfer_evidence"]
    assert dyn_te["quantity_reads"] == [
        {"index": 0, "quantity": 50.0, "reads": [{"ref": "cash:user:payer", "value": 80.0}]}
    ]
    assert dyn_te["availability"] == [
        {
            "from": "user:payer",
            "asset_type": "CASH",
            "symbol": "CASH",
            "required": 50.0,
            "available": 80.0,
            "ratio": pytest.approx(80.0 / 50.0),
            "reason": "ok",
        }
    ]
    assert dyn_te["shortfall_by_from"] == {}
    assert dyn_te["scaled_legs"][0]["quantity"] == pytest.approx(50.0)
    assert dyn_payload["completes_contract"] is True
    dynamic = explain_contract_execution(cid, observer="user:payer", settlement_event_id=dyn_payload["settlement_event_id"])
    assert dynamic["formula"]["cash_total"] == pytest.approx(50.0)
    assert dynamic["actual"]["cash_total"] == pytest.approx(50.0)
    assert dynamic["transfer_evidence"]["quantity_reads"][0]["reads"][0]["value"] == pytest.approx(80.0)
    assert dynamic["coverage"]["complete"] is True
    assert dynamic["completion"]["status"] == "verified"

    # --- (d) Unavailable RIGHT makes the whole mixed group atomic ------------
    env.new_room()
    env.set_time(T0)
    create_account("user:payer", owner_type="user", initial_cash=100.0)
    create_account("user:payee", owner_type="user", initial_cash=0.0)
    create_account("user:other", owner_type="user", initial_cash=10000.0)
    _issue_right("right:slot-other", holder_id="user:other")
    service = _service()
    cid = _manual_contract(
        service,
        transfers=[
            _transfer("user:payer", "user:payee", 10.0),
            _transfer("user:payer", "user:payee", 1.0, asset_type="RIGHT", symbol="right:slot-other"),
        ],
        parties=["user:payer", "user:payee"],
        required_signers=["user:payer", "user:payee"],
        creator="user:payer",
    )
    service.settle_contract(contract_id=cid, actor_id="user:payer")

    assert get_contract_row(cid).status == "DEFAULTED"
    assert _cash("user:payer") == pytest.approx(100.0)
    assert _cash("user:payee") == pytest.approx(0.0)
    assert _cash("user:other") == pytest.approx(10000.0)
    assert _right_row("right:slot-other")["holder_id"] == "user:other"
    assert _ledger_rows() == []
    right_settled = _settled_events(cid)
    right_payload = right_settled[0]["payload"]
    right_te = right_payload["transfer_evidence"]
    assert right_te["fill_ratio"] == pytest.approx(0.0)
    assert right_te["raw_global_ratio"] == pytest.approx(0.0)
    assert right_te["global_ratio"] == pytest.approx(0.0)
    assert right_te["right_indivisible"] is True
    assert right_te["scaled_legs"] == []
    right_availability = {
        (item["from"], item["asset_type"], item["symbol"]): item for item in right_te["availability"]
    }
    assert right_availability[("user:payer", "CASH", "CASH")]["available"] == pytest.approx(100.0)
    assert right_availability[("user:payer", "CASH", "CASH")]["reason"] == "ok"
    assert right_availability[("user:payer", "RIGHT", "right:slot-other")]["available"] == pytest.approx(0.0)
    assert right_availability[("user:payer", "RIGHT", "right:slot-other")]["reason"] == "right_not_held"
    assert right_te["shortfall_by_from"]["user:payer"]["CASH:CASH"] == pytest.approx(10.0)
    assert right_te["shortfall_by_from"]["user:payer"]["RIGHT:right:slot-other"] == pytest.approx(1.0)
    right_explanation = explain_contract_execution(
        cid, observer="user:payer", settlement_event_id=right_payload["settlement_event_id"]
    )
    assert right_explanation["actual"]["state"] == "executed_zero_paid"
    assert right_explanation["actual"]["cash_total"] == 0.0
    assert right_explanation["formula"]["cash_total"] == pytest.approx(10.0)
    assert right_explanation["default_evidence"]["reason_codes"] == ["right_not_held"]
    assert right_explanation["default_evidence"]["policy_causes"] == ["right_indivisible"]
    assert "right_not_held" in right_explanation["summary"]
    assert "right_indivisible" in right_explanation["summary"]
    assert right_explanation["completion"]["status"] == "verified"
    assert right_explanation["completion"]["completes_contract"]["recorded"] is False


# ---------------------------------------------------------------------------
# 3. run_rules evidence / digest / parity with manual settle
# ---------------------------------------------------------------------------


def test_run_rules_evidence_digest_and_manual_parity(env):
    env.new_room()
    env.set_time(T0)
    create_account("user:payer_r", owner_type="user", initial_cash=100.0)
    create_account("user:payee_r", owner_type="user", initial_cash=0.0)
    service = _service()
    r_terms = {
        "rules": [
            _rule(
                "r_parity",
                [_transfer("user:payer_r", "user:payee_r", 60.0)],
                condition=True,
            )
        ]
    }
    r_cid = _create_contract(
        service,
        terms=r_terms,
        parties=["user:payer_r", "user:payee_r"],
        required_signers=["user:payer_r", "user:payee_r"],
        creator="user:payer_r",
    )
    service.run_rules(contract_id=r_cid, actor_id="user:payer_r")
    r_events = _rule_events(r_cid)
    assert len(r_events) == 1
    r_payload = r_events[0]["payload"]
    assert r_payload["executed"] is True
    assert r_payload["completes_contract"] is True
    assert r_payload["runs_before"] == 0 and r_payload["runs_after"] == 1
    assert r_payload["terms_digest"] == _sha_terms(r_terms)
    assert r_payload["terms_rules_count"] == 1
    assert "terms" not in r_payload
    r_sid = r_payload["settlement_event_id"]
    assert len(_ledger_rows(r_sid)) == 2
    assert _cash("user:payer_r") == pytest.approx(40.0)
    assert _cash("user:payee_r") == pytest.approx(60.0)
    r_cash = (_cash("user:payer_r"), _cash("user:payee_r"))
    r_ledger = _ledger_rows(r_sid)
    r_explanation = explain_contract_execution(r_cid, observer="user:payer_r", rule_id="r_parity")
    assert r_explanation["formula"]["source"] == "transfer_evidence"
    assert r_explanation["formula"]["cash_total"] == pytest.approx(60.0)
    assert r_explanation["actual"]["cash_total"] == pytest.approx(60.0)
    assert r_explanation["transfer_evidence"]["source"] == "contract.rule_executed.transfer_evidence"
    assert r_explanation["terms"]["verified"] is True
    assert r_explanation["completion"]["status"] == "verified"
    assert r_explanation["completion"]["kind"] == "rule_execution"
    assert r_explanation["completion"]["runs"]["recorded"] == {"runs_before": 0, "runs_after": 1}
    assert r_explanation["completion"]["runs"]["derived"]["runs_before"] == 0
    assert r_explanation["completion"]["runs"]["derived"]["runs_after"] == 1
    assert r_explanation["completion"]["runs"]["status"] == "verified"
    assert r_explanation["completion"]["completes_contract"]["recorded"] is True
    assert r_explanation["completion"]["completes_contract"]["derived"] is True
    assert r_explanation["completion"]["completes_contract"]["all_rules_exhausted_after"] is True
    assert r_explanation["completion"]["completes_contract"]["basis"] == "all_rules_exhausted_after_target"
    assert r_explanation["completion"]["settlement_identity"]["settlement_event_id"] == r_sid
    assert r_explanation["completion"]["settlement_identity"]["rule_runs"] is True
    by_sid = explain_settlement_event(r_sid, observer="user:payer_r")
    assert by_sid["target"]["settlement_event_id"] == r_sid
    assert by_sid["formula"]["cash_total"] == pytest.approx(60.0)

    # --- Manual settle with the identical structure/terms ---------------------
    env.new_room()
    env.set_time(T0)
    create_account("user:payer_m", owner_type="user", initial_cash=100.0)
    create_account("user:payee_m", owner_type="user", initial_cash=0.0)
    service = _service()
    m_terms = {
        "transfers": [
            _transfer("user:payer_m", "user:payee_m", 60.0),
        ]
    }
    m_cid = _create_contract(
        service,
        terms=m_terms,
        parties=["user:payer_m", "user:payee_m"],
        required_signers=["user:payer_m", "user:payee_m"],
        creator="user:payer_m",
        kind="CUSTOM",
    )
    service.settle_contract(contract_id=m_cid, actor_id="user:payer_m")
    m_payload = _settled_events(m_cid)[0]["payload"]
    m_explanation = explain_contract_execution(
        m_cid, observer="user:payer_m", settlement_event_id=m_payload["settlement_event_id"]
    )

    mapping = {
        "user:payer_r": "user:payer",
        "user:payee_r": "user:payee",
        "user:payer_m": "user:payer",
        "user:payee_m": "user:payee",
    }
    r_te = _norm_accounts(r_payload["transfer_evidence"], mapping)
    m_te = _norm_accounts(m_payload["transfer_evidence"], mapping)
    for key in (
        "quantity_reads",
        "availability",
        "min_fill_ratio",
        "raw_global_ratio",
        "global_ratio",
        "fill_ratio",
        "right_indivisible",
        "shortfall_by_from",
        "scaled_legs",
    ):
        assert r_te[key] == m_te[key], f"transfer_evidence.{key} diverged"

    # Formula/actual/evidence口径 are the same for the same structure.
    assert r_explanation["formula"]["source"] == m_explanation["formula"]["source"] == "transfer_evidence"
    assert r_explanation["formula"]["cash_total"] == pytest.approx(m_explanation["formula"]["cash_total"])
    assert r_explanation["formula"]["fill_ratio"] == pytest.approx(m_explanation["formula"]["fill_ratio"])
    assert r_explanation["actual"]["cash_total"] == pytest.approx(m_explanation["actual"]["cash_total"])
    assert r_explanation["actual"]["state"] == m_explanation["actual"]["state"] == "paid"
    assert r_explanation["claims"]["can_claim_money_arrived"] == m_explanation["claims"]["can_claim_money_arrived"]
    assert r_explanation["claims"]["can_claim_formula_obligation_paid_in_full"] is True
    assert m_explanation["claims"]["can_claim_formula_obligation_paid_in_full"] is True
    assert r_cash == (_cash("user:payer_m"), _cash("user:payee_m")) == (pytest.approx(40.0), pytest.approx(60.0))
    def _ledger_tuples(rows, mapping):
        return sorted(
            (mapping.get(row["account_id"], row["account_id"]), row["asset_type"], round(float(row["delta"]), 6))
            for row in rows
        )

    assert _ledger_tuples(r_ledger, mapping) == _ledger_tuples(
        _ledger_rows(m_payload["settlement_event_id"]), mapping
    )
    # Matching completion conclusions, different execution kinds.
    assert r_explanation["completion"]["completes_contract"]["recorded"] is True
    assert m_explanation["completion"]["completes_contract"]["recorded"] is True
    assert r_explanation["completion"]["runs"]["status"] == "verified"
    assert m_explanation["completion"]["runs"]["status"] == "not_applicable_no_rule_runs"
    # Manual settlement still has no rule condition; rule execution keeps its own.
    assert r_explanation["condition"]["result"] is True
    assert m_explanation["condition"]["expression_status"] == "not_applicable"
    assert m_explanation["condition"]["result"] is None

    # --- Partial/dynamic parity (formula reads + shortfall + scaled legs) -----
    def _parity_world(*, manual: bool) -> dict:
        env.new_room()
        env.set_time(T0)
        create_account("user:payer", owner_type="user", initial_cash=90.0)
        create_account("user:payee", owner_type="user", initial_cash=0.0)
        service = _service()
        qty = {"expr": {"op": "min", "args": [120.0, {"var": "cash:user:payer"}]}}
        transfers = [
            _transfer("user:payer", "user:payee", qty),
            _transfer("user:payer", "user:payee", 12.0),
        ]
        default_policy = {"params": {"min_fill_ratio": 0.5}}
        if manual:
            terms = {"transfers": transfers, "default_policy": default_policy}
            cid = _create_contract(
                service,
                terms=terms,
                parties=["user:payer", "user:payee"],
                required_signers=["user:payer", "user:payee"],
                creator="user:payer",
                kind="CUSTOM",
            )
            service.settle_contract(contract_id=cid, actor_id="user:payer")
            payload = _settled_events(cid)[0]["payload"]
            explanation = explain_contract_execution(
                cid, observer="user:payer", settlement_event_id=payload["settlement_event_id"]
            )
        else:
            terms = {
                "rules": [_rule("r_par", transfers)],
                "default_policy": default_policy,
            }
            cid = _create_contract(
                service,
                terms=terms,
                parties=["user:payer", "user:payee"],
                required_signers=["user:payer", "user:payee"],
                creator="user:payer",
            )
            service.run_rules(contract_id=cid, actor_id="user:payer")
            payload = _rule_events(cid)[0]["payload"]
            explanation = explain_contract_execution(cid, observer="user:payer", rule_id="r_par")
        return {
            "payload": payload,
            "explanation": explanation,
            "payer_cash": _cash("user:payer"),
            "payee_cash": _cash("user:payee"),
            "ledger": sorted(
                (row["account_id"], row["asset_type"], round(float(row["delta"]), 6))
                for row in _ledger_rows(payload["settlement_event_id"])
            ),
        }

    rule_world = _parity_world(manual=False)
    manual_world = _parity_world(manual=True)
    # min(120, 90) + 12 = 102 required; only 90 available -> fill_ratio 90/102.
    expected_ratio = 90.0 / 102.0
    for world in (rule_world, manual_world):
        te = world["payload"]["transfer_evidence"]
        assert te["fill_ratio"] == pytest.approx(expected_ratio)
        assert te["raw_global_ratio"] == pytest.approx(expected_ratio)
        assert te["min_fill_ratio"] == pytest.approx(0.5)
        assert te["shortfall_by_from"]["user:payer"]["CASH:CASH"] == pytest.approx(12.0)
        scaled_quantities = [leg["quantity"] for leg in te["scaled_legs"]]
        assert scaled_quantities == [pytest.approx(90.0 * expected_ratio), pytest.approx(12.0 * expected_ratio)]
        assert sum(scaled_quantities) == pytest.approx(90.0)
        assert world["payer_cash"] == pytest.approx(0.0)
        assert world["payee_cash"] == pytest.approx(90.0)
        assert world["payload"]["completes_contract"] is False
        assert world["explanation"]["execution"]["execution_state"] == "executed_defaulted_partial"
        assert world["explanation"]["formula"]["cash_total"] == pytest.approx(102.0)
        assert world["explanation"]["actual"]["cash_total"] == pytest.approx(90.0)
        assert world["explanation"]["actual"]["scaled_legs_ledger_matches"] is True
        assert world["explanation"]["completion"]["status"] == "verified"
        assert world["explanation"]["completion"]["completes_contract"]["recorded"] is False
        assert world["explanation"]["completion"]["completes_contract"]["derived"] is False
    assert rule_world["ledger"] == manual_world["ledger"]
    assert rule_world["payload"]["transfer_evidence"]["quantity_reads"] == manual_world["payload"]["transfer_evidence"]["quantity_reads"]
    assert rule_world["payload"]["transfer_evidence"]["availability"] == manual_world["payload"]["transfer_evidence"]["availability"]
    assert rule_world["payload"]["transfer_evidence"]["shortfall_by_from"] == manual_world["payload"]["transfer_evidence"]["shortfall_by_from"]
    assert rule_world["payload"]["transfer_evidence"]["scaled_legs"] == manual_world["payload"]["transfer_evidence"]["scaled_legs"]
    assert rule_world["explanation"]["actual"]["cash_total"] == pytest.approx(manual_world["explanation"]["actual"]["cash_total"])
    assert rule_world["explanation"]["formula"]["cash_total"] == pytest.approx(manual_world["explanation"]["formula"]["cash_total"])


# ---------------------------------------------------------------------------
# 4. Periods / completion markers vs condition-false / retries / technical fail
# ---------------------------------------------------------------------------


def test_period_completion_markers_are_derived_checked_and_not_confused(env):
    # --- (a) Two rules in one run: only the last execution completes --------
    env.new_room()
    env.set_time(T0)
    create_account("user:payer", owner_type="user", initial_cash=100.0)
    create_account("user:payee", owner_type="user", initial_cash=0.0)
    service = _service()
    cid = _rule_contract(
        service,
        rules=[
            _rule("r_first", [_transfer("user:payer", "user:payee", 10.0)]),
            _rule("r_second", [_transfer("user:payer", "user:payee", 20.0)]),
        ],
        parties=["user:payer", "user:payee"],
        required_signers=["user:payer", "user:payee"],
        creator="user:payer",
    )
    service.run_rules(contract_id=cid, actor_id="user:payer")
    events = _rule_events(cid)
    assert [event["payload"]["rule_id"] for event in events] == ["r_first", "r_second"]
    first_payload, second_payload = events[0]["payload"], events[1]["payload"]
    assert (first_payload["runs_before"], first_payload["runs_after"]) == (0, 1)
    assert (second_payload["runs_before"], second_payload["runs_after"]) == (0, 1)
    assert first_payload["completes_contract"] is False
    assert second_payload["completes_contract"] is True
    assert first_payload["settlement_event_id"] != second_payload["settlement_event_id"]
    assert get_contract_row(cid).status == "SETTLED"
    assert _cash("user:payer") == pytest.approx(70.0)
    assert _cash("user:payee") == pytest.approx(30.0)

    first = explain_contract_execution(cid, observer="user:payer", rule_id="r_first")
    second = explain_contract_execution(cid, observer="user:payer", rule_id="r_second")
    assert first["formula"]["cash_total"] == pytest.approx(10.0)
    assert first["actual"]["cash_total"] == pytest.approx(10.0)
    assert first["completion"]["status"] == "verified"
    assert first["completion"]["completes_contract"]["recorded"] is False
    assert first["completion"]["completes_contract"]["derived"] is False
    assert first["completion"]["completes_contract"]["basis"] == "rules_remaining_after_target"
    assert second["formula"]["cash_total"] == pytest.approx(20.0)
    assert second["actual"]["cash_total"] == pytest.approx(20.0)
    assert second["completion"]["status"] == "verified"
    assert second["completion"]["completes_contract"]["recorded"] is True
    assert second["completion"]["completes_contract"]["derived"] is True
    assert second["completion"]["completes_contract"]["basis"] == "all_rules_exhausted_after_target"
    # Each receipt is counted once at contract level (no double counting of the
    # 10 + 20 legs).
    contract_view = explain_contract(cid, observer="user:payer")
    assert contract_view["attempt_count"] == 2
    assert contract_view["executed_count"] == 2
    assert contract_view["actual_totals"]["cash_total"] == pytest.approx(30.0)
    assert sum(item["actual"]["cash_total"] for item in contract_view["executions"]) == pytest.approx(30.0)
    assert contract_view["claims"]["can_claim_money_arrived"] is True

    # --- (b) Interval rule: retry blocked, next period independent -----------
    env.new_room()
    env.set_time(T1)
    create_account("user:payer", owner_type="user", initial_cash=100.0)
    create_account("user:payee", owner_type="user", initial_cash=0.0)
    service = _service()
    cid = _rule_contract(
        service,
        rules=[
            _rule(
                "r_period",
                [_transfer("user:payer", "user:payee", 7.0)],
                schedule={"type": "interval", "interval_seconds": 3600, "max_runs": 2},
            )
        ],
        parties=["user:payer", "user:payee"],
        required_signers=["user:payer", "user:payee"],
        creator="user:payer",
    )
    service.run_rules(contract_id=cid, actor_id="user:payer")
    rows = _rule_events(cid)
    assert len(rows) == 1
    first = rows[0]["payload"]
    assert (first["runs_before"], first["runs_after"]) == (0, 1)
    assert first["completes_contract"] is False
    assert get_contract_row(cid).status == "ACTIVE"
    first_sid = first["settlement_event_id"]
    assert first_sid
    assert _cash("user:payer") == pytest.approx(93.0)

    # Same economic instant: schedule blocked receipt, no payment, no runs.
    service.run_rules(contract_id=cid, actor_id="user:payer")
    rows = _rule_events(cid)
    assert len(rows) == 2
    blocked = rows[1]["payload"]
    assert blocked["evaluated"] is False and blocked["executed"] is False
    assert blocked["reason"] == "schedule blocked"
    assert blocked["settlement_event_id"] is None
    assert (blocked["runs_before"], blocked["runs_after"]) == (1, 1)
    assert blocked["completes_contract"] is None
    assert _cash("user:payer") == pytest.approx(93.0)
    blocked_view = explain_contract_execution(
        cid, observer="user:payer", execution_event_id=rows[1]["event_id"]
    )
    assert blocked_view["execution"]["execution_state"] == "schedule_blocked"
    assert blocked_view["completion"]["status"] == "not_applicable"
    assert blocked_view["completion"]["runs"]["recorded"] == {"runs_before": 1, "runs_after": 1}
    assert blocked_view["completion"]["runs"]["derived"]["runs_before"] == 1
    assert blocked_view["completion"]["runs"]["derived"]["runs_after"] == 1
    assert blocked_view["completion"]["completes_contract"]["recorded"] is None
    assert blocked_view["completion"]["completes_contract"]["derived"] is None

    # Next period at T2 is an independent execution with a new settlement id.
    env.set_time(T2)
    service.run_rules(contract_id=cid, actor_id="user:payer")
    rows = _rule_events(cid)
    assert len(rows) == 3
    second = rows[2]["payload"]
    assert second["executed"] is True
    assert (second["runs_before"], second["runs_after"]) == (1, 2)
    assert second["completes_contract"] is True
    second_sid = second["settlement_event_id"]
    assert second_sid != first_sid
    assert get_contract_row(cid).status == "SETTLED"
    assert _cash("user:payer") == pytest.approx(86.0)
    assert _cash("user:payee") == pytest.approx(14.0)
    assert len(_ledger_rows(first_sid)) == 2
    assert len(_ledger_rows(second_sid)) == 2

    period_view = explain_contract(cid, observer="user:payer", as_of=T2)
    assert period_view["attempt_count"] == 3
    assert period_view["executed_count"] == 2
    assert period_view["actual_totals"]["cash_total"] == pytest.approx(14.0)
    assert [item["execution"]["run_index"] for item in period_view["executions"]] == [1, None, 2]
    assert period_view["executions"][1]["actual"]["state"] == "not_attempted"
    run2 = explain_contract_execution(cid, observer="user:payer", rule_id="r_period", run_index=2)
    assert run2["execution"]["run_index"] == 2
    assert run2["execution"]["runs_before"] == 1 and run2["execution"]["runs_after"] == 2
    assert run2["target"]["settlement_event_id"] == second_sid
    assert run2["completion"]["status"] == "verified"
    assert run2["completion"]["runs"]["recorded"] == {"runs_before": 1, "runs_after": 2}
    assert run2["completion"]["completes_contract"]["recorded"] is True
    assert run2["completion"]["completes_contract"]["derived"] is True
    assert run2["actual"]["cash_total"] == pytest.approx(7.0)
    run1 = explain_contract_execution(cid, observer="user:payer", rule_id="r_period", run_index=1)
    assert run1["completion"]["status"] == "verified"
    assert run1["completion"]["completes_contract"]["recorded"] is False
    assert run1["completion"]["completes_contract"]["derived"] is False
    assert run1["target"]["settlement_event_id"] == first_sid
    # Reading the same settlement twice never re-sums it.
    before_reads = _fingerprint()
    assert explain_contract_execution(cid, observer="user:payer", rule_id="r_period", run_index=2) == run2
    assert explain_settlement_event(second_sid, observer="user:payer")["actual"]["cash_total"] == pytest.approx(7.0)
    assert _fingerprint() == before_reads

    # --- (c) Condition false: receipt records runs, completion is N/A --------
    env.new_room()
    env.set_time(T0)
    create_account("user:payer", owner_type="user", initial_cash=100.0)
    create_account("user:payee", owner_type="user", initial_cash=0.0)
    service = _service()
    cid = _rule_contract(
        service,
        rules=[
            _rule(
                "r_false",
                [_transfer("user:payer", "user:payee", 5.0)],
                condition=False,
            )
        ],
        parties=["user:payer", "user:payee"],
        required_signers=["user:payer", "user:payee"],
        creator="user:payer",
    )
    service.run_rules(contract_id=cid, actor_id="user:payer")
    rows = _rule_events(cid)
    assert len(rows) == 1
    false_payload = rows[0]["payload"]
    assert false_payload["evaluated"] is True and false_payload["executed"] is False
    assert false_payload["reason"] == "condition false"
    assert false_payload["settlement_event_id"] is None
    assert (false_payload["runs_before"], false_payload["runs_after"]) == (0, 0)
    assert false_payload["completes_contract"] is None
    assert false_payload["terms_digest"] == _sha_terms(json.loads(get_contract_row(cid).terms_json))
    assert false_payload["condition_evidence"]["result"] is False
    assert _cash("user:payer") == pytest.approx(100.0)
    assert _ledger_rows() == []
    assert get_contract_row(cid).status == "ACTIVE"
    false_view = explain_contract_execution(cid, observer="user:payer", rule_id="r_false")
    assert false_view["execution"]["execution_state"] == "condition_false"
    assert false_view["condition"]["result"] is False
    assert false_view["formula"]["status"] == "not_incurred"
    assert false_view["actual"]["state"] == "not_attempted"
    assert false_view["completion"]["status"] == "not_applicable"
    assert false_view["completion"]["runs"]["status"] == "verified"
    assert false_view["completion"]["completes_contract"]["recorded"] is None
    assert false_view["completion"]["completes_contract"]["derived"] is None
    assert false_view["completion"]["completes_contract"]["all_rules_exhausted_after"] is None
    assert false_view["terms"]["verified"] is True

    # --- (d) Technical failure: rollback leaves no partial evidence marker ---
    env.new_room()
    env.set_time(T0)
    create_account("user:payer", owner_type="user", initial_cash=100.0)
    create_account("user:payee", owner_type="user", initial_cash=0.0)
    setup = _service()
    cid = _rule_contract(
        setup,
        rules=[_rule("r_tech", [_transfer("user:payer", "user:payee", 9.0)])],
        parties=["user:payer", "user:payee"],
        required_signers=["user:payer", "user:payee"],
        creator="user:payer",
    )
    events_before = _events(cid)
    failing = _service(_FailOnRuleExecutedEventStore())
    with pytest.raises(RuntimeError, match="injected rule event failure"):
        failing.run_rules(contract_id=cid, actor_id="user:payer")
    assert _events(cid) == events_before
    assert _ledger_rows() == []
    assert _cash("user:payer") == pytest.approx(100.0)
    assert get_contract_row(cid).status == "ACTIVE"
    assert get_contract_row(cid).rule_state_json in (None, "", "{}")
    rolled_back = explain_contract(cid, observer="user:payer")
    assert rolled_back["executions"] == []
    assert any(item["code"] == "no_execution_receipt" for item in rolled_back["unknowns"])

    # Retry succeeds once; the completion marker belongs to the committed run.
    setup.run_rules(contract_id=cid, actor_id="user:payer")
    rows = _rule_events(cid)
    assert len(rows) == 1
    payload = rows[0]["payload"]
    assert (payload["runs_before"], payload["runs_after"]) == (0, 1)
    assert payload["completes_contract"] is True
    assert _cash("user:payer") == pytest.approx(91.0)
    assert get_contract_row(cid).status == "SETTLED"
    retried = explain_contract_execution(cid, observer="user:payer", rule_id="r_tech")
    assert retried["completion"]["status"] == "verified"
    assert retried["completion"]["completes_contract"]["recorded"] is True
    assert retried["completion"]["completes_contract"]["derived"] is True


