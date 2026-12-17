"""Boundary/isolation/refusal tests for bounded contract-choice counterfactuals.

Covers condition-false and not-due rule outcomes, actor/trigger-policy refusal
matrix (CREATOR_ONLY/ANY_SIGNER/SYSTEM_ONLY/scheduled-only/outsider/empty),
invited third-party payer authorization, legacy events without evidence,
pinned/paused/running clocks and as_of, snapshot size guard/temp cleanup,
cross-room isolation, inactive/terminal contracts, concurrent trials + real
writes, and outer-transaction (committed-snapshot-only) behaviour.

Core success/default/permission cases live in
``test_economic_counterfactual.py``.  Every case uses a real isolated SQLite
room under ``tmp_path``; no model, network or shared player database is touched.
"""

from __future__ import annotations

import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
TESTS = Path(__file__).resolve().parent
for _path in (SRC, TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from ifrontier.app import room_meta
from ifrontier.infra.sqlite.contracts import get_contract as get_contract_record
from ifrontier.infra.sqlite.db import (
    close_connection,
    get_connection,
    room_id_var,
    transaction,
)
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import get_snapshot
from ifrontier.services.contracts import ContractService, trusted_system_execution
from ifrontier.services.economic_explain import (
    explain_contract,
    simulate_contract_rule_choice,
)
from ifrontier.services.game_time import pause_room_clock, room_clock_state
from counterfactual_test_helpers import (  # noqa: E402
    ALL_OR_NOTHING,
    T0,
    T1,
    T2,
    _assert_clean_formal_state,
    _assert_no_temp_left,
    _blob,
    _create,
    _event_rows,
    _fingerprint,
    _ledger_rows,
    _real_rule_explanation,
    _rule,
    _seed,
    _semantic_explanation,
    _service,
    _transfer,
    env,
)


def test_condition_false_matches_real_execution(env):
    room = env.new_room()
    env.set_time(T0)
    _seed("user:payer", 10000.0)
    _seed("user:payee", 0.0)
    service = _service()
    condition = {"op": ">=", "left": {"var": "cash:user:payer"}, "right": 20000}
    cid = _create(
        service,
        title="condition false",
        parties=["user:payer", "user:payee"],
        required_signers=["user:payer", "user:payee"],
        creator="user:payer",
        rules=[_rule("r_cond", [_transfer("user:payer", "user:payee", 5000.0)], condition=condition)],
        default_policy=ALL_OR_NOTHING,
        trigger_policy={"run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"}},
    )
    before_fp = _fingerprint()
    result = simulate_contract_rule_choice(cid, observer="user:payer", actor_id="user:payer")
    assert result["status"] == "ok"
    assert _fingerprint() == before_fp
    hyp = result["hypothetical"]
    outcome = hyp["outcomes"][0]
    assert outcome["execution_state"] == "condition_false"
    assert outcome["executed"] is False
    assert outcome["evaluated"] is True
    assert outcome["reason"] == "condition false"
    assert hyp["projected_contract_status"] == "ACTIVE"
    # A non-executed attempt never increments runs and writes no rule_state entry.
    assert hyp["projected_rule_runs"] == {}
    assert hyp["predicted_entries"] == []
    assert hyp["predicted_cash_total"] == pytest.approx(0.0)
    expl = outcome["explanation"]
    assert expl["condition"]["result"] is False
    assert expl["condition"]["readings"][0]["value"] == pytest.approx(10000.0)
    assert expl["formula"]["status"] == "not_incurred"
    assert expl["actual"]["state"] == "not_attempted"
    assert expl["claims"]["can_claim_money_arrived"] is False
    assert expl["settlement"]["contract_status_current"] == "ACTIVE"
    assert "条件不成立" in result["summary"]
    assert result["formal"]["contract_status"] == "ACTIVE"
    _assert_clean_formal_state(
        env, before_fp, cid, cash={"user:payer": 10000.0, "user:payee": 0.0}
    )

    # A condition-false attempt still writes a real rule receipt; the trial did not.
    service.run_rules(contract_id=cid, actor_id="user:payer")
    real = _real_rule_explanation(cid, "user:payer", "r_cond")
    assert _semantic_explanation(expl) == _semantic_explanation(real)
    assert real["execution"]["execution_state"] == "condition_false"
    assert get_contract_record(cid).status == "ACTIVE"
    assert get_snapshot("user:payer").cash == pytest.approx(10000.0)
    assert _ledger_rows() == []
    assert len(_event_rows(cid, "rule_executed")) == 1
    assert _fingerprint() != before_fp

def test_not_due_manual_and_scheduled_skip_match_real_behavior(env):
    # (a) manual actor, interval first_run=after_interval: real engine appends a
    # "schedule blocked" receipt without any payment.
    room = env.new_room()
    env.set_time(T0)
    _seed("user:payer", 10000.0)
    _seed("user:payee", 0.0)
    service = _service()
    cid = _create(
        service,
        title="interval not due",
        parties=["user:payer", "user:payee"],
        required_signers=["user:payer", "user:payee"],
        creator="user:payer",
        rules=[
            _rule(
                "r_interval",
                [_transfer("user:payer", "user:payee", 100.0)],
                schedule={
                    "type": "interval",
                    "interval_seconds": 3600,
                    "max_runs": 1,
                    "first_run": "after_interval",
                },
            )
        ],
        default_policy=ALL_OR_NOTHING,
        trigger_policy={"run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"}},
    )
    before_fp = _fingerprint()
    not_due = simulate_contract_rule_choice(cid, observer="user:payer", actor_id="user:payer")
    assert not_due["status"] == "ok"
    assert _fingerprint() == before_fp
    hyp = not_due["hypothetical"]
    outcome = hyp["outcomes"][0]
    assert outcome["execution_state"] == "schedule_blocked"
    assert outcome["executed"] is False
    assert outcome["evaluated"] is False
    assert outcome["receipt_written"] is True
    assert hyp["projected_contract_status"] == "ACTIVE"
    assert hyp["predicted_entries"] == []
    expl = outcome["explanation"]
    assert expl["condition"]["result"] is None
    assert expl["actual"]["state"] == "not_attempted"
    assert "尚未到期" in not_due["summary"]
    _assert_clean_formal_state(
        env, before_fp, cid, cash={"user:payer": 10000.0, "user:payee": 0.0}
    )

    service.run_rules(contract_id=cid, actor_id="user:payer")
    real = _real_rule_explanation(cid, "user:payer", "r_interval")
    assert _semantic_explanation(expl) == _semantic_explanation(real)
    assert real["execution"]["execution_state"] == "schedule_blocked"
    assert get_contract_record(cid).status == "ACTIVE"
    assert get_snapshot("user:payer").cash == pytest.approx(10000.0)
    assert len(_event_rows(cid, "rule_executed")) == 1

    # At T0 + 3600 the same trial becomes due and matches the real run.
    env.set_time(T1)
    due = simulate_contract_rule_choice(cid, observer="user:payer", actor_id="user:payer")
    assert due["status"] == "ok"
    due_outcome = due["hypothetical"]["outcomes"][0]
    assert due_outcome["execution_state"] == "executed_paid"
    assert due["hypothetical"]["projected_contract_status"] == "SETTLED"
    service.run_rules(contract_id=cid, actor_id="user:payer")
    real_due = _real_rule_explanation(cid, "user:payer", "r_interval")
    assert _semantic_explanation(due_outcome["explanation"]) == _semantic_explanation(real_due)
    assert get_contract_record(cid).status == "SETTLED"
    assert get_snapshot("user:payee").cash == pytest.approx(100.0)

    # (b) scheduled-only contract: a manual actor is refused; system:tick is legal.
    # Use new accounts so the previous run's state cannot interfere.
    env.set_time(T0)  # activate at T0 so the interval is due at T1
    _seed("user:s_payer", 10000.0)
    _seed("user:s_payee", 0.0)
    scheduled = _create(
        service,
        title="scheduled only",
        parties=["user:s_payer", "user:s_payee"],
        required_signers=["user:s_payer", "user:s_payee"],
        creator="user:s_payer",
        rules=[
            _rule(
                "r_sched",
                [_transfer("user:s_payer", "user:s_payee", 100.0)],
                schedule={
                    "type": "interval",
                    "interval_seconds": 3600,
                    "max_runs": 1,
                    "first_run": "after_interval",
                },
            )
        ],
        default_policy=ALL_OR_NOTHING,
        trigger_policy={"run_rules": {"actor_scope": "SYSTEM_ONLY", "execution_mode": "SCHEDULED"}},
    )
    before_sched_fp = _fingerprint()
    manual = simulate_contract_rule_choice(
        scheduled, observer="user:s_payer", actor_id="user:s_payer"
    )
    assert manual["status"] == "not_feasible"
    assert manual["feasibility"]["code"] in {
        "actor_not_authorized",
        "manual_trigger_not_allowed",
    }
    assert manual["hypothetical"] is None
    assert _fingerprint() == before_sched_fp

    # Not due: system scheduler writes no per-tick receipt. The trial reconstructs
    # the skip from the same schedule helpers without touching the formal DB.
    skip = simulate_contract_rule_choice(scheduled, observer="user:s_payer", actor_id="system:tick")
    assert skip["status"] == "ok"
    assert _fingerprint() == before_sched_fp
    skip_outcome = skip["hypothetical"]["outcomes"][0]
    assert skip_outcome["execution_state"] == "schedule_blocked"
    assert skip_outcome["receipt_written"] is False
    assert skip_outcome["explanation"] is None
    assert skip["hypothetical"]["projected_contract_status"] == "ACTIVE"
    assert skip["hypothetical"]["predicted_entries"] == []
    assert _event_rows(scheduled, "rule_executed") == []  # scheduler skip writes no receipt
    # Real scheduler tick at the same instant also writes nothing.
    with trusted_system_execution():
        service.run_rules(contract_id=scheduled, actor_id="system:tick")
    assert _event_rows(scheduled, "rule_executed") == []
    assert get_contract_record(scheduled).status == "ACTIVE"
    assert get_snapshot("user:s_payer").cash == pytest.approx(10000.0)

    env.set_time(T1)
    due_sched = simulate_contract_rule_choice(
        scheduled, observer="user:s_payer", actor_id="system:tick"
    )
    assert due_sched["status"] == "ok"
    due_sched_outcome = due_sched["hypothetical"]["outcomes"][0]
    assert due_sched_outcome["execution_state"] == "executed_paid"
    assert due_sched["hypothetical"]["projected_contract_status"] == "SETTLED"
    with trusted_system_execution():
        service.run_rules(contract_id=scheduled, actor_id="system:tick")
    real_sched = _real_rule_explanation(scheduled, "user:s_payer", "r_sched")
    assert _semantic_explanation(due_sched_outcome["explanation"]) == _semantic_explanation(
        real_sched
    )
    assert get_contract_record(scheduled).status == "SETTLED"
    assert get_snapshot("user:s_payee").cash == pytest.approx(100.0)
    _assert_no_temp_left(env)

def test_actor_authorization_matrix_and_no_hidden_condition_leak(env):
    room = env.new_room()
    env.set_time(T0)
    _seed("user:creator", 12345.0)
    _seed("user:signer", 10000.0)
    _seed("user:third", 10000.0)
    _seed("user:payer", 10000.0)
    _seed("user:payee", 0.0)
    service = _service()

    # -- CREATOR_ONLY ----------------------------------------------------------
    condition = {"op": ">=", "left": {"var": "cash:user:creator"}, "right": 7777}
    creator_only = _create(
        service,
        title="creator only trigger",
        parties=["user:creator", "user:signer"],
        required_signers=["user:creator", "user:signer"],
        creator="user:creator",
        rules=[_rule("r_c", [_transfer("user:creator", "user:signer", 100.0)], condition=condition)],
        default_policy=ALL_OR_NOTHING,
        trigger_policy={"run_rules": {"actor_scope": "CREATOR_ONLY", "execution_mode": "MANUAL"}},
    )
    before_fp = _fingerprint()
    rejected = simulate_contract_rule_choice(
        creator_only, observer="user:signer", actor_id="user:signer"
    )
    assert rejected["status"] == "not_feasible"
    assert rejected["feasibility"]["code"] == "actor_not_authorized"
    assert rejected["hypothetical"] is None
    assert rejected["formal"]["explanation"]["executions"] == []
    # The rejected actor path must not evaluate the hidden condition: no raw
    # balance, no availability, no simulation result.
    assert "12345" not in _blob(rejected)
    assert "readings" not in _blob(rejected)
    assert "availability" not in _blob(rejected)
    assert "conditions" not in _blob(rejected)
    assert _fingerprint() == before_fp
    assert _event_rows(creator_only, "rule_executed") == []

    allowed = simulate_contract_rule_choice(
        creator_only, observer="user:creator", actor_id="user:creator"
    )
    assert allowed["status"] == "ok"
    assert allowed["hypothetical"]["outcomes"][0]["execution_state"] == "executed_paid"
    assert allowed["hypothetical"]["outcomes"][0]["explanation"]["condition"]["readings"][0]["value"] == pytest.approx(12345.0)
    assert _fingerprint() == before_fp

    # -- ANY_SIGNER: a party who is neither signer, required signer nor creator
    #    is refused; a signed required signer may trigger.
    _seed("user:ns_creator", 10000.0)
    _seed("user:ns_signer", 10000.0)
    _seed("user:ns_third", 10000.0)
    any_signer = _create(
        service,
        title="any signer trigger",
        parties=["user:ns_creator", "user:ns_signer", "user:ns_third"],
        required_signers=["user:ns_creator", "user:ns_signer"],
        creator="user:ns_creator",
        rules=[_rule("r_s", [_transfer("user:ns_creator", "user:ns_signer", 100.0)])],
        trigger_policy={"run_rules": {"actor_scope": "ANY_SIGNER", "execution_mode": "MANUAL"}},
    )
    before_signer_fp = _fingerprint()
    refused = simulate_contract_rule_choice(
        any_signer, observer="user:ns_third", actor_id="user:ns_third"
    )
    assert refused["status"] == "not_feasible"
    assert refused["feasibility"]["code"] == "actor_not_authorized"
    assert refused["hypothetical"] is None
    assert _fingerprint() == before_signer_fp
    signed = simulate_contract_rule_choice(
        any_signer, observer="user:ns_signer", actor_id="user:ns_signer"
    )
    assert signed["status"] == "ok"
    assert signed["hypothetical"]["outcomes"][0]["execution_state"] == "executed_paid"
    assert _fingerprint() == before_signer_fp

    # -- SYSTEM_ONLY / SCHEDULED: only the scheduler identity is legal.
    _seed("user:sys_creator", 10000.0)
    _seed("user:sys_payee", 0.0)
    system_only = _create(
        service,
        title="system only trigger",
        parties=["user:sys_creator", "user:sys_payee"],
        required_signers=["user:sys_creator", "user:sys_payee"],
        creator="user:sys_creator",
        rules=[_rule("r_sys", [_transfer("user:sys_creator", "user:sys_payee", 100.0)])],
        trigger_policy={"run_rules": {"actor_scope": "SYSTEM_ONLY", "execution_mode": "SCHEDULED"}},
    )
    before_system_fp = _fingerprint()
    manual_refused = simulate_contract_rule_choice(
        system_only, observer="user:sys_creator", actor_id="user:sys_creator"
    )
    assert manual_refused["status"] == "not_feasible"
    assert manual_refused["feasibility"]["code"] in {
        "actor_not_authorized",
        "manual_trigger_not_allowed",
    }
    assert manual_refused["hypothetical"] is None
    assert _fingerprint() == before_system_fp
    system_ok = simulate_contract_rule_choice(
        system_only, observer="user:sys_creator", actor_id="system:tick"
    )
    assert system_ok["status"] == "ok"
    assert system_ok["hypothetical"]["outcomes"][0]["execution_state"] == "executed_paid"
    assert system_ok["hypothetical"]["outcomes"][0]["explanation"]["execution"]["actor"] == "system:tick"
    assert _fingerprint() == before_system_fp

    # -- manual-only execution mode refuses the system scheduler.
    _seed("user:man_creator", 10000.0)
    _seed("user:man_payee", 0.0)
    _seed("user:outsider", 10000.0)
    manual_only = _create(
        service,
        title="manual only trigger",
        parties=["user:man_creator", "user:man_payee"],
        required_signers=["user:man_creator", "user:man_payee"],
        creator="user:man_creator",
        rules=[_rule("r_man", [_transfer("user:man_creator", "user:man_payee", 100.0)])],
        trigger_policy={"run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"}},
    )
    before_manual_fp = _fingerprint()
    system_refused = simulate_contract_rule_choice(
        manual_only, observer="user:man_creator", actor_id="system:tick"
    )
    assert system_refused["status"] == "not_feasible"
    assert system_refused["feasibility"]["code"] == "system_trigger_not_scheduled"
    assert system_refused["hypothetical"] is None
    assert _fingerprint() == before_manual_fp
    # A non-party actor on an ANY_PARTY contract is refused.
    outsider = simulate_contract_rule_choice(
        manual_only, observer="user:man_creator", actor_id="user:outsider"
    )
    assert outsider["status"] == "not_feasible"
    assert outsider["feasibility"]["code"] == "actor_not_authorized"
    assert outsider["hypothetical"] is None
    assert _fingerprint() == before_manual_fp

    # -- missing actor identity is refused before any evaluation ----------------
    missing_actor = simulate_contract_rule_choice(
        manual_only, observer="user:man_creator", actor_id=""
    )
    assert missing_actor["status"] == "not_feasible"
    assert missing_actor["feasibility"]["code"] == "actor_not_authorized"
    assert _fingerprint() == before_manual_fp
    _assert_no_temp_left(env)

def test_invited_third_party_payer_signs_and_triggers(env):
    room = env.new_room()
    env.set_time(T0)
    _seed("user:payee", 10000.0)
    _seed("user:third", 10000.0)
    _seed("user:outsider", 10000.0)
    service = _service()
    cid = _create(
        service,
        title="third party payer",
        parties=["user:payee", "user:third"],
        required_signers=["user:payee", "user:third"],
        creator="user:payee",
        rules=[_rule("r_third", [_transfer("user:third", "user:payee", 4000.0)])],
        default_policy=ALL_OR_NOTHING,
        trigger_policy={"run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"}},
    )
    before_fp = _fingerprint()
    # The third party signed the debit and is a party, so it may trigger. The
    # observer (payee) is a contract reader but not the payer account owner.
    result = simulate_contract_rule_choice(cid, observer="user:payee", actor_id="user:third")
    assert result["status"] == "ok"
    assert _fingerprint() == before_fp
    outcome = result["hypothetical"]["outcomes"][0]
    assert outcome["execution_state"] == "executed_paid"
    assert outcome["explanation"]["execution"]["actor"] == "user:third"
    assert result["hypothetical"]["predicted_entries"][0]["from"] == "user:third"
    assert result["hypothetical"]["predicted_entries"][0]["to"] == "user:payee"
    # Payee is not the payer account owner: third party's raw cash is redacted.
    payee_expl = outcome["explanation"]
    assert payee_expl["condition"]["result"] is True
    assert payee_expl["transfer_evidence"]["availability"][0]["available"] is None
    assert payee_expl["transfer_evidence"]["availability"][0]["reason"] == "insufficient_permission"
    assert "10000" not in _blob(result["hypothetical"])
    _assert_clean_formal_state(
        env, before_fp, cid, cash={"user:payee": 10000.0, "user:third": 10000.0}
    )

    service.run_rules(contract_id=cid, actor_id="user:third")
    real = _real_rule_explanation(cid, "user:payee", "r_third")
    assert _semantic_explanation(payee_expl) == _semantic_explanation(real)
    assert get_snapshot("user:third").cash == pytest.approx(6000.0)
    assert get_snapshot("user:payee").cash == pytest.approx(14000.0)
    assert get_contract_record(cid).status == "SETTLED"

    # An unsigned payer on an old/tampered ACTIVE contract is rejected by the
    # engine before any write and is not treated as an economic default.
    _seed("user:unsigned", 10000.0)
    legacy = _create(
        service,
        title="legacy active unsigned payer",
        parties=["user:payee", "user:third", "user:unsigned"],
        required_signers=["user:payee", "user:third"],
        creator="user:payee",
        rules=[_rule("r_legacy", [_transfer("user:unsigned", "user:payee", 50.0)])],
        trigger_policy={"run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"}},
        activate=False,
    )
    conn = get_connection()
    with conn:
        conn.execute(
            "UPDATE contracts SET status = 'ACTIVE', status_changed_at = ?, activated_at = ? "
            "WHERE contract_id = ?",
            (T0, T0, legacy),
        )
    before_legacy_fp = _fingerprint()
    refusal = simulate_contract_rule_choice(
        legacy, observer="user:payee", actor_id="user:payee"
    )
    assert refusal["status"] == "not_feasible"
    assert refusal["feasibility"]["code"] == "debit_not_authorized"
    assert refusal["hypothetical"] is None
    # The public refusal does not echo the engine's detailed authorization
    # message (which names the unsigned payer and the missing signature).
    assert "user:unsigned" not in _blob(refusal["feasibility"])
    assert "requires a signature" not in _blob(refusal["feasibility"])
    assert _fingerprint() == before_legacy_fp
    assert _event_rows(legacy, "rule_executed") == []
    assert _event_rows(legacy, "defaulted") == []
    assert get_contract_record(legacy).status == "ACTIVE"
    assert get_snapshot("user:unsigned").cash == pytest.approx(10000.0)
    # The real engine also refuses, without side effects or an economic default.
    with pytest.raises(ValueError, match="authorization"):
        service.run_rules(contract_id=legacy, actor_id="user:payee")
    assert _fingerprint() == before_legacy_fp
    _assert_no_temp_left(env)

def test_old_event_unknown_is_preserved_and_not_backfilled(env):
    room = env.new_room()
    env.set_time(T0)
    _seed("user:payer", 10000.0)
    _seed("user:payee", 0.0)
    service = _service()
    cid = _create(
        service,
        title="legacy interval",
        parties=["user:payer", "user:payee"],
        required_signers=["user:payer", "user:payee"],
        creator="user:payer",
        rules=[
            _rule(
                "r_period",
                [_transfer("user:payer", "user:payee", 100.0)],
                schedule={"type": "interval", "interval_seconds": 3600, "max_runs": 2},
            )
        ],
        default_policy=ALL_OR_NOTHING,
        trigger_policy={"run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"}},
    )
    service.run_rules(contract_id=cid, actor_id="user:payer")
    first_event = _event_rows(cid, "rule_executed")[0]
    # Simulate an old receipt that predates detailed evidence recording: remove
    # condition_evidence and transfer_evidence from its payload.
    payload = dict(first_event["payload"])
    payload.pop("condition_evidence", None)
    payload.pop("transfer_evidence", None)
    conn = get_connection()
    with conn:
        conn.execute(
            "UPDATE events SET payload_json = ? WHERE event_id = ?",
            (json.dumps(payload, ensure_ascii=False), first_event["event_id"]),
        )
    before_fp = _fingerprint()
    formal_before = explain_contract(cid, observer="user:payer", as_of=T1)
    assert formal_before["unknowns"], "expected degraded unknown evidence"
    assert any(item["code"] == "transfer_evidence_not_recorded" for item in formal_before["unknowns"])

    env.set_time(T1)  # second interval run is due
    result = simulate_contract_rule_choice(cid, observer="user:payer", actor_id="user:payer")
    assert result["status"] == "ok"
    assert _fingerprint() == before_fp
    # Formal gaps survive in formal.explanation and are also surfaced top-level.
    assert result["formal"]["explanation"] == formal_before
    assert any(
        item["code"] == "transfer_evidence_not_recorded"
        for item in result["formal"]["explanation"]["unknowns"]
    )
    assert any(item["code"] == "transfer_evidence_not_recorded" for item in result["unknowns"])
    # The old receipt still lacks evidence in the snapshot; only the new trial
    # receipt has fresh evidence, and the trial did not rewrite history.
    old_payload = _event_rows(cid, "rule_executed")[0]["payload"]
    assert "transfer_evidence" not in old_payload
    assert "condition_evidence" not in old_payload
    hyp = result["hypothetical"]
    assert hyp["projected_contract_status"] == "SETTLED"
    assert hyp["projected_rule_runs"] == {"r_period": 2}
    new_outcome = hyp["outcomes"][0]
    assert new_outcome["execution_state"] == "executed_paid"
    assert new_outcome["explanation"]["transfer_evidence"]["present"] is True
    assert new_outcome["explanation"]["condition"]["evidence_status"] == "recorded"
    assert any(item["code"] == "independent_debt_not_modeled" for item in result["unknowns"])

    # Real second run at T1 matches the trial; the old unknown stays in formal
    # history (only the new event carries evidence).
    service.run_rules(contract_id=cid, actor_id="user:payer")
    real = _real_rule_explanation(cid, "user:payer", "r_period")
    assert _semantic_explanation(new_outcome["explanation"]) == _semantic_explanation(real)
    all_rule_events = _event_rows(cid, "rule_executed")
    assert len(all_rule_events) == 2
    assert "transfer_evidence" not in all_rule_events[0]["payload"]
    assert "transfer_evidence" in all_rule_events[1]["payload"]
    after_real = explain_contract(cid, observer="user:payer", as_of=T1)
    assert any(item["code"] == "transfer_evidence_not_recorded" for item in after_real["unknowns"])
    assert get_contract_record(cid).status == "SETTLED"
    assert _fingerprint() != before_fp
    _assert_no_temp_left(env)

def test_as_of_requires_current_economic_instant_when_clock_pinned(env):
    room = env.new_room()
    env.set_time(T0)
    _seed("user:payer", 10000.0)
    _seed("user:payee", 0.0)
    service = _service()
    cid = _create(
        service,
        title="as_of pinned",
        parties=["user:payer", "user:payee"],
        required_signers=["user:payer", "user:payee"],
        creator="user:payer",
        rules=[_rule("r_pay", [_transfer("user:payer", "user:payee", 100.0)])],
        default_policy=ALL_OR_NOTHING,
        trigger_policy={"run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"}},
    )
    before_fp = _fingerprint()
    ok = simulate_contract_rule_choice(
        cid, observer="user:payer", actor_id="user:payer", as_of=T0
    )
    assert ok["status"] == "ok"
    assert ok["as_of"] == T0
    assert ok["coverage"]["time"]["as_of_basis"] == "frozen_room_clock_at_as_of"
    assert ok["coverage"]["time"]["snapshot_at"] == T0
    assert ok["hypothetical"]["executed_at"] == T0
    assert _fingerprint() == before_fp

    future = simulate_contract_rule_choice(
        cid, observer="user:payer", actor_id="user:payer", as_of=T1
    )
    assert future["status"] == "not_feasible"
    assert future["feasibility"]["code"] == "as_of_not_current_economic_instant"
    assert future["hypothetical"] is None
    assert future["feasibility"]["detail"]["requested_as_of"] == T1
    assert future["feasibility"]["detail"]["current_economic_instant"] == T0
    assert _fingerprint() == before_fp

    past = simulate_contract_rule_choice(
        cid, observer="user:payer", actor_id="user:payer", as_of="2026-12-15T09:00:00+00:00"
    )
    assert past["status"] == "not_feasible"
    assert past["feasibility"]["code"] == "as_of_not_current_economic_instant"
    assert _fingerprint() == before_fp
    _assert_no_temp_left(env)

def test_paused_room_clock_is_frozen_for_trial_and_not_advanced(env):
    room = env.new_room()
    # Enable game time through room metadata and pause the room at T1.
    env.monkeypatch.delenv("IF_GAME_NOW_UTC", raising=False)
    env.monkeypatch.setenv("IF_GAME_TIME_ENABLED", "true")
    room_meta.create_or_update_room_meta(
        room,
        "user:payer",
        game_settings={
            "game_time_enabled": True,
            "game_epoch_utc": T0,
            "game_time_paused": False,
        },
    )
    paused_state = pause_room_clock(room_id=room, real_now_utc=T1)
    assert paused_state["paused"] is True
    assert paused_state["logical_now_utc"] == T1
    meta_before = room_meta.get_room_meta_path(room).read_text(encoding="utf-8")

    _seed("user:payer", 10000.0)
    _seed("user:payee", 0.0)
    service = _service()
    cid = _create(
        service,
        title="paused room",
        parties=["user:payer", "user:payee"],
        required_signers=["user:payer", "user:payee"],
        creator="user:payer",
        rules=[_rule("r_pay", [_transfer("user:payer", "user:payee", 500.0)])],
        default_policy=ALL_OR_NOTHING,
        trigger_policy={"run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"}},
    )
    assert get_contract_record(cid).activated_at == T1
    clock_before = room_clock_state(room_id=room)
    assert clock_before["paused"] is True and clock_before["logical_now_utc"] == T1
    before_fp = _fingerprint()

    mismatched = simulate_contract_rule_choice(
        cid, observer="user:payer", actor_id="user:payer", as_of=T2
    )
    assert mismatched["status"] == "not_feasible"
    assert mismatched["feasibility"]["code"] == "as_of_not_current_economic_instant"
    assert _fingerprint() == before_fp

    result = simulate_contract_rule_choice(
        cid, observer="user:payer", actor_id="user:payer", as_of=T1
    )
    assert result["status"] == "ok"
    assert result["formal"]["captured_at"] == T1
    assert result["hypothetical"]["executed_at"] == T1
    assert result["hypothetical"]["projected_contract_status"] == "SETTLED"
    assert result["hypothetical"]["outcomes"][0]["execution_state"] == "executed_paid"
    assert result["coverage"]["time"]["clock_paused"] is True
    assert result["coverage"]["time"]["clock_frozen"] is True
    assert result["coverage"]["time"]["time_source"] == "room clock paused at anchor"
    # No formal mutation and the clock/meta are untouched.
    assert _fingerprint() == before_fp
    clock_after = room_clock_state(room_id=room)
    assert clock_after["paused"] is True and clock_after["logical_now_utc"] == T1
    assert room_meta.get_room_meta_path(room).read_text(encoding="utf-8") == meta_before
    assert get_snapshot("user:payer").cash == pytest.approx(10000.0)
    _assert_clean_formal_state(
        env, before_fp, cid, cash={"user:payer": 10000.0, "user:payee": 0.0}
    )

    # Real run while still paused at T1 matches and only then changes state.
    service.run_rules(contract_id=cid, actor_id="user:payer")
    real = _real_rule_explanation(cid, "user:payer", "r_pay")
    assert _semantic_explanation(result["hypothetical"]["outcomes"][0]["explanation"]) == _semantic_explanation(real)
    assert get_snapshot("user:payer").cash == pytest.approx(9500.0)
    assert get_snapshot("user:payee").cash == pytest.approx(500.0)
    assert get_contract_record(cid).status == "SETTLED"
    assert room_clock_state(room_id=room)["logical_now_utc"] == T1
    _assert_no_temp_left(env)

def test_snapshot_size_guard_fails_closed_without_copying_or_leaking(env):
    room = env.new_room()
    env.set_time(T0)
    _seed("user:payer", 10000.0)
    _seed("user:payee", 0.0)
    service = _service()
    cid = _create(
        service,
        title="size guard",
        parties=["user:payer", "user:payee"],
        required_signers=["user:payer", "user:payee"],
        creator="user:payer",
        rules=[_rule("r_pay", [_transfer("user:payer", "user:payee", 100.0)])],
        trigger_policy={"run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"}},
    )
    before_fp = _fingerprint()
    env.monkeypatch.setenv("IF_COUNTERFACTUAL_MAX_SNAPSHOT_BYTES", "1")
    refused = simulate_contract_rule_choice(cid, observer="user:payer", actor_id="user:payer")
    assert refused["status"] == "not_feasible"
    assert refused["feasibility"]["code"] == "snapshot_too_large"
    assert refused["feasibility"]["stage"] == "snapshot"
    assert refused["feasibility"]["detail"]["limit_bytes"] == 1
    assert refused["feasibility"]["detail"]["source_bytes"] > 1
    assert refused["feasibility"]["detail"]["max_snapshot_env"] == "IF_COUNTERFACTUAL_MAX_SNAPSHOT_BYTES"
    assert refused["hypothetical"] is None
    # Minimal formal facts only; no evidence beyond what the observer can read.
    assert refused["formal"]["contract_status"] == "ACTIVE"
    assert refused["formal"]["explanation"] is None
    assert _fingerprint() == before_fp
    _assert_no_temp_left(env)
    assert _event_rows(cid, "rule_executed") == []
    assert _ledger_rows() == []
    assert get_snapshot("user:payer").cash == pytest.approx(10000.0)

    # Raising the limit restores the trial; no cache or stale state remains.
    env.monkeypatch.delenv("IF_COUNTERFACTUAL_MAX_SNAPSHOT_BYTES")
    allowed = simulate_contract_rule_choice(cid, observer="user:payer", actor_id="user:payer")
    assert allowed["status"] == "ok"
    assert allowed["hypothetical"]["projected_contract_status"] == "SETTLED"
    assert _fingerprint() == before_fp
    _assert_no_temp_left(env)

def test_concurrent_trials_and_real_write_do_not_interfere(env):
    room = env.new_room()
    env.set_time(T0)
    _seed("user:payer", 10000.0)
    _seed("user:payee", 0.0)
    _seed("user:c", 10000.0)
    _seed("user:d", 0.0)
    service = _service()
    cid_a = _create(
        service,
        title="concurrent trial target",
        parties=["user:payer", "user:payee"],
        required_signers=["user:payer", "user:payee"],
        creator="user:payer",
        rules=[_rule("r_a", [_transfer("user:payer", "user:payee", 3000.0)])],
        default_policy=ALL_OR_NOTHING,
        trigger_policy={"run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"}},
    )
    cid_b = _create(
        service,
        title="concurrent real target",
        parties=["user:c", "user:d"],
        required_signers=["user:c", "user:d"],
        creator="user:c",
        rules=[_rule("r_b", [_transfer("user:c", "user:d", 1000.0)])],
        default_policy=ALL_OR_NOTHING,
        trigger_policy={"run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"}},
    )
    before_fp = _fingerprint()
    barrier = threading.Barrier(2, timeout=15)
    errors: list[BaseException] = []

    def _trial_worker():
        token = room_id_var.set(room)
        try:
            barrier.wait()
            return simulate_contract_rule_choice(
                cid_a, observer="user:payer", actor_id="user:payer"
            )
        finally:
            close_connection(room)
            room_id_var.reset(token)

    def _real_worker():
        token = room_id_var.set(room)
        try:
            barrier.wait()
            ContractService(SqliteEventStore()).run_rules(
                contract_id=cid_b, actor_id="user:c"
            )
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)
            raise
        finally:
            close_connection(room)
            room_id_var.reset(token)

    with ThreadPoolExecutor(max_workers=2) as pool:
        trial_future = pool.submit(_trial_worker)
        real_future = pool.submit(_real_worker)
        trial_result = trial_future.result(timeout=30)
        real_future.result(timeout=30)
    assert errors == []
    assert trial_result["status"] == "ok"
    hypothetical = trial_result["hypothetical"]
    # Snapshot consistency: the trial on A was taken around the same time as the
    # real write on a *different* contract B, yet A's formal state is clean and
    # B's committed change is never attributed to A or to the trial.
    assert trial_result["formal"]["contract_status"] == "ACTIVE"
    assert trial_result["formal"]["rule_runs"] == {}
    assert trial_result["formal"]["explanation"]["executions"] == []
    assert hypothetical["projected_contract_status"] == "SETTLED"
    assert hypothetical["predicted_entries"][0]["from"] == "user:payer"
    assert hypothetical["predicted_entries"][0]["to"] == "user:payee"
    assert get_contract_record(cid_a).status == "ACTIVE"
    assert get_contract_record(cid_b).status == "SETTLED"
    assert get_snapshot("user:c").cash == pytest.approx(9000.0)
    assert get_snapshot("user:d").cash == pytest.approx(1000.0)
    assert get_snapshot("user:payer").cash == pytest.approx(10000.0)
    assert get_snapshot("user:payee").cash == pytest.approx(0.0)
    after_b_fp = _fingerprint()
    assert after_b_fp != before_fp
    # Only B's formal execution changed the DB; no trial rows were written.
    assert _event_rows(cid_a, "rule_executed") == []
    assert _event_rows(cid_a, "settled") == []
    contract_a_event_ids = {row["event_id"] for row in _event_rows(cid_a)}
    assert all(row["event_id"] not in contract_a_event_ids for row in _ledger_rows())
    # A fresh trial on A now still matches the concurrent trial (stable snapshot;
    # B's real write does not disturb A's trial), and A's formal state is still
    # ACTIVE when the trial runs.
    after_result = simulate_contract_rule_choice(
        cid_a, observer="user:payer", actor_id="user:payer"
    )
    assert after_result == trial_result
    assert _fingerprint() == after_b_fp
    assert get_contract_record(cid_a).status == "ACTIVE"

    # The real execution of A then matches the trial and changes only A.
    service.run_rules(contract_id=cid_a, actor_id="user:payer")
    real_a = _real_rule_explanation(cid_a, "user:payer", "r_a")
    assert _semantic_explanation(hypothetical["outcomes"][0]["explanation"]) == _semantic_explanation(real_a)
    assert get_contract_record(cid_a).status == "SETTLED"
    assert get_snapshot("user:payer").cash == pytest.approx(7000.0)
    assert get_snapshot("user:payee").cash == pytest.approx(3000.0)
    assert get_snapshot("user:c").cash == pytest.approx(9000.0)
    assert get_snapshot("user:d").cash == pytest.approx(1000.0)
    _assert_no_temp_left(env)

def test_inactive_and_terminal_contracts_are_not_feasible(env):
    room = env.new_room()
    env.set_time(T0)
    _seed("user:payer", 10000.0)
    _seed("user:payee", 0.0)
    service = _service()

    signed = _create(
        service,
        title="signed only",
        parties=["user:payer", "user:payee"],
        required_signers=["user:payer", "user:payee"],
        creator="user:payer",
        rules=[_rule("r_pay", [_transfer("user:payer", "user:payee", 100.0)])],
        trigger_policy={"run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"}},
        activate=False,
    )
    before_fp = _fingerprint()
    result = simulate_contract_rule_choice(signed, observer="user:payer", actor_id="user:payer")
    assert result["status"] == "not_feasible"
    assert result["feasibility"]["code"] == "contract_not_active"
    assert result["feasibility"]["detail"]["contract_status"] == "SIGNED"
    assert result["hypothetical"] is None
    assert result["formal"]["contract_status"] == "SIGNED"
    assert _fingerprint() == before_fp

    # DEFAULTED contract.
    defaulted = _create(
        service,
        title="already defaulted",
        parties=["user:payer", "user:payee"],
        required_signers=["user:payer", "user:payee"],
        creator="user:payer",
        rules=[_rule("r_pay", [_transfer("user:payer", "user:payee", 15000.0)])],
        default_policy=ALL_OR_NOTHING,
        trigger_policy={"run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"}},
    )
    service.run_rules(contract_id=defaulted, actor_id="user:payer")
    assert get_contract_record(defaulted).status == "DEFAULTED"
    before_default_fp = _fingerprint()
    terminal_default = simulate_contract_rule_choice(
        defaulted, observer="user:payer", actor_id="user:payer"
    )
    assert terminal_default["status"] == "not_feasible"
    assert terminal_default["feasibility"]["code"] == "contract_not_active"
    assert terminal_default["feasibility"]["detail"]["contract_status"] == "DEFAULTED"
    assert terminal_default["hypothetical"] is None
    assert _fingerprint() == before_default_fp

    # SETTLED contract, and a settle on a contract without top-level transfers.
    settled = _create(
        service,
        title="already settled",
        parties=["user:payer", "user:payee"],
        required_signers=["user:payer", "user:payee"],
        creator="user:payer",
        rules=[_rule("r_pay", [_transfer("user:payer", "user:payee", 100.0)])],
        trigger_policy={"run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"}},
    )
    service.run_rules(contract_id=settled, actor_id="user:payer")
    assert get_contract_record(settled).status == "SETTLED"
    before_settled_fp = _fingerprint()
    terminal_settled = simulate_contract_rule_choice(
        settled, observer="user:payer", actor_id="user:payer"
    )
    assert terminal_settled["status"] == "not_feasible"
    assert terminal_settled["feasibility"]["code"] == "contract_not_active"
    assert terminal_settled["formal"]["explanation"]["executions"]
    assert _fingerprint() == before_settled_fp

    # A rules-only contract has no top-level transfers for manual settle;
    # a settle-only contract has no rules for run_rules.
    _seed("user:r_payer", 10000.0)
    _seed("user:r_payee", 10000.0)
    rules_only = _create(
        service,
        title="rules only",
        parties=["user:r_payer", "user:r_payee"],
        required_signers=["user:r_payer", "user:r_payee"],
        creator="user:r_payer",
        rules=[_rule("r_only", [_transfer("user:r_payer", "user:r_payee", 10.0)])],
    )
    settle_only = _create(
        service,
        title="settle only",
        parties=["user:r_payer", "user:r_payee"],
        required_signers=["user:r_payer", "user:r_payee"],
        creator="user:r_payer",
        transfers=[_transfer("user:r_payer", "user:r_payee", 10.0)],
        kind="CUSTOM",
    )
    before_apply_fp = _fingerprint()
    no_transfers = simulate_contract_rule_choice(
        rules_only, observer="user:r_payer", actor_id="user:r_payer", action="settle"
    )
    no_rules = simulate_contract_rule_choice(
        settle_only, observer="user:r_payer", actor_id="user:r_payer", action="run_rules"
    )
    assert no_transfers["status"] == "not_feasible"
    assert no_transfers["feasibility"]["code"] == "contract_transfers_missing"
    assert no_rules["status"] == "not_feasible"
    assert no_rules["feasibility"]["code"] == "no_rules"
    assert _fingerprint() == before_apply_fp
    _assert_no_temp_left(env)

def test_cross_room_contract_is_denied_without_reading_the_other_room(env):
    room_a = env.new_room()
    env.set_time(T0)
    _seed("user:payer", 10000.0)
    _seed("user:payee", 0.0)
    service = _service()
    cid_a = _create(
        service,
        title="room A private contract",
        parties=["user:payer", "user:payee"],
        required_signers=["user:payer", "user:payee"],
        creator="user:payer",
        rules=[_rule("r_a", [_transfer("user:payer", "user:payee", 10.0)])],
        trigger_policy={"run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"}},
    )
    fp_a = _fingerprint()

    room_b = env.new_room()  # current room is now B
    _seed("user:b1", 10000.0)
    _seed("user:b2", 0.0)
    fp_b = _fingerprint()
    denied = simulate_contract_rule_choice(cid_a, observer="user:payer", actor_id="user:payer")
    missing = simulate_contract_rule_choice(str(uuid4()), observer="user:payer", actor_id="user:payer")
    assert denied["status"] == "denied"
    assert denied == missing
    for secret in (cid_a, "room A private contract", "user:payee", "10.0"):
        assert secret not in _blob(denied)
    # Room B was never read beyond the denied lookup and was not modified.
    assert _fingerprint() == fp_b
    _assert_no_temp_left(env)
    with env.use(room_a):
        assert _fingerprint() == fp_a
        # The same trial works normally in its own room.
        ok = simulate_contract_rule_choice(cid_a, observer="user:payer", actor_id="user:payer")
        assert ok["status"] == "ok"
        assert _fingerprint() == fp_a
    _assert_no_temp_left(env)

def test_running_clock_records_actual_instant_and_rejects_stale_as_of(env):
    env.monkeypatch.delenv("IF_GAME_NOW_UTC", raising=False)
    env.monkeypatch.setenv("IF_GAME_TIME_ENABLED", "false")
    room = env.new_room()
    _seed("user:payer", 10000.0)
    _seed("user:payee", 0.0)
    service = _service()
    cid = _create(
        service,
        title="running clock",
        parties=["user:payer", "user:payee"],
        required_signers=["user:payer", "user:payee"],
        creator="user:payer",
        rules=[_rule("r_pay", [_transfer("user:payer", "user:payee", 100.0)])],
        default_policy=ALL_OR_NOTHING,
        trigger_policy={"run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"}},
    )
    before_fp = _fingerprint()
    stale = simulate_contract_rule_choice(
        cid, observer="user:payer", actor_id="user:payer", as_of=T0
    )
    assert stale["status"] == "not_feasible"
    assert stale["feasibility"]["code"] == "as_of_not_current_economic_instant"
    assert stale["hypothetical"] is None
    assert _fingerprint() == before_fp

    ok = simulate_contract_rule_choice(cid, observer="user:payer", actor_id="user:payer")
    assert ok["status"] == "ok"
    assert ok["coverage"]["time"]["clock_frozen"] is False
    assert ok["coverage"]["time"]["as_of_basis"] == "current_economic_instant"
    assert ok["hypothetical"]["outcomes"][0]["execution_state"] == "executed_paid"
    assert ok["hypothetical"]["projected_contract_status"] == "SETTLED"
    executed_at = datetime.fromisoformat(
        str(ok["hypothetical"]["executed_at"]).replace("Z", "+00:00")
    )
    now_utc = datetime.now(timezone.utc)
    assert abs((now_utc - executed_at).total_seconds()) < 60
    assert _fingerprint() == before_fp
    _assert_no_temp_left(env)

    # The real run at the running clock still produces the same economic result.
    service.run_rules(contract_id=cid, actor_id="user:payer")
    assert get_contract_record(cid).status == "SETTLED"
    assert get_snapshot("user:payer").cash == pytest.approx(9900.0)
    assert get_snapshot("user:payee").cash == pytest.approx(100.0)
    assert _event_rows(cid, "rule_executed")[0]["payload"]["executed"] is True

def test_trial_inside_outer_transaction_reads_committed_snapshot_only(env):
    room = env.new_room()
    env.set_time(T0)
    _seed("user:payer", 10000.0)
    _seed("user:payee", 0.0)
    service = _service()
    condition = {"op": ">=", "left": {"var": "cash:user:payer"}, "right": 15000}
    cid = _create(
        service,
        title="committed snapshot only",
        parties=["user:payer", "user:payee"],
        required_signers=["user:payer", "user:payee"],
        creator="user:payer",
        rules=[_rule("r_cond", [_transfer("user:payer", "user:payee", 100.0)], condition=condition)],
        default_policy=ALL_OR_NOTHING,
        trigger_policy={"run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"}},
    )
    before_fp = _fingerprint()
    captured = {}
    with pytest.raises(RuntimeError, match="rollback"):
        with transaction() as conn:
            # An uncommitted balance change that would flip the condition true.
            conn.execute(
                "UPDATE accounts SET cash = ? WHERE account_id = ?",
                (20000.0, "user:payer"),
            )
            captured["result"] = simulate_contract_rule_choice(
                cid, observer="user:payer", actor_id="user:payer"
            )
            raise RuntimeError("rollback")

    result = captured["result"]
    # The trial saw the committed balance (10000), not the uncommitted 20000.
    assert result["status"] == "ok"
    outcome = result["hypothetical"]["outcomes"][0]
    assert outcome["execution_state"] == "condition_false"
    assert outcome["explanation"]["condition"]["readings"][0]["value"] == pytest.approx(10000.0)
    assert outcome["explanation"]["condition"]["result"] is False
    assert result["formal"]["contract_status"] == "ACTIVE"
    # The outer transaction rolled back; nothing the trial did leaked into it.
    assert get_snapshot("user:payer").cash == pytest.approx(10000.0)
    assert _fingerprint() == before_fp
    assert _event_rows(cid, "rule_executed") == []
    _assert_no_temp_left(env)

    # The real run on the committed state reproduces the trial outcome.
    service.run_rules(contract_id=cid, actor_id="user:payer")
    real = _real_rule_explanation(cid, "user:payer", "r_cond")
    assert _semantic_explanation(outcome["explanation"]) == _semantic_explanation(real)
    assert get_snapshot("user:payer").cash == pytest.approx(10000.0)
    assert get_contract_record(cid).status == "ACTIVE"
