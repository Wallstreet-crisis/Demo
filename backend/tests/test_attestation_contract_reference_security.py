"""Security, validation, budget, tamper and scheduling scenarios for P3.

Design 18 E01 §5/§6/§10.  Every malformed, duplicate, unbound, over-budget,
tampered, wrong-target, unauthorised or failing attestation reference must fail
closed: no payment, no event and no rule-state change.  The real scheduler path
must skip before a statement is issued, pay once afterwards and recover from a
technical failure without side effects.

All tests use isolated real SQLite rooms and the offline deterministic adapter;
no default database, network or online model is touched.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime

import pytest

from attestation_fixture import T1, T2, base_request, env, open_case

from ifrontier.infra.sqlite.contracts import (
    get_contract as get_contract_record,
    save_contract_terms,
)
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.services import attestation_contract_refs as att_refs
from ifrontier.services import attestation_reference as reference
from ifrontier.services.contract_rules import (
    eval_condition,
    parse_transfers,
    resolve_var,
)
from ifrontier.services.economic_explain import explain_contract_execution
from ifrontier.services.rule_scheduler import ContractRuleScheduler

from attestation_contract_reference_support import (
    PROTOCOL,
    T1_30,
    _binding,
    _cash_pair,
    _cash_transfer,
    _claim_count,
    _contract_event_count,
    _create_rule_contract,
    _eq,
    _issue_claim,
    _ledger_count,
    _ne,
    _open_exception_case,
    _ref,
    _rule,
    _rule_event_rows,
    _rule_events,
    _service,
    _terms,
    _tick_issue,
)


# ---------------------------------------------------------------------------
# 4. Binding / condition validation and budgets (activation fails closed)
# ---------------------------------------------------------------------------


def _synthetic_case() -> dict:
    return {
        "case_id": "validation-case",
        "claim_id": "validation-claim",
        "window_start": T1,
        "window_end": T2,
    }


def test_binding_and_condition_validation_rejects_malformed_duplicate_unbound_and_illegal_usage(env):
    env.new_room()
    svc = env.service()
    contracts = _service()
    env.set_time(T1)
    synthetic = _synthetic_case()
    base = _binding(synthetic, pinned=True, conclusions=["FOUND"])
    ref = _ref(base)
    other = _binding(synthetic, pinned=True, conclusions=["FOUND"], accept_corrections=True)
    other_ref = _ref(other)
    good_transfer = [_cash_transfer(100.0)]

    invalid = [
        (
            "malformed_missing_case",
            {
                "attestation_bindings": [{"protocol_version": PROTOCOL, "claim_id": "claim-x"}],
                "rules": [_rule("r1", _eq(ref), good_transfer)],
            },
            "malformed",
        ),
        (
            "malformed_window",
            {
                "attestation_bindings": [
                    _binding(synthetic, observation_start=T2, observation_end=T1)
                ],
                "rules": [_rule("r1", _eq(ref), good_transfer)],
            },
            "malformed",
        ),
        (
            "malformed_half_window",
            {
                "attestation_bindings": [
                    _binding(synthetic, observation_start=T1, observation_end=None)
                ],
                "rules": [_rule("r1", _eq(ref), good_transfer)],
            },
            "malformed",
        ),
        (
            "malformed_statement_kind",
            {
                "attestation_bindings": [_binding(synthetic, kinds=["NOT_A_KIND"])],
                "rules": [_rule("r1", _eq(ref), good_transfer)],
            },
            "malformed",
        ),
        (
            "malformed_conclusion",
            {
                "attestation_bindings": [_binding(synthetic, conclusions=["MAYBE"])],
                "rules": [_rule("r1", _eq(ref), good_transfer)],
            },
            "malformed",
        ),
        (
            "binding_not_object",
            {
                "attestation_bindings": ["not-an-object"],
                "rules": [_rule("r1", _eq(ref), good_transfer)],
            },
            "must be a binding object",
        ),
        (
            "bindings_not_list",
            {
                "attestation_bindings": "not-a-list",
                "rules": [_rule("r1", _eq(ref), good_transfer)],
            },
            "must be a list of binding objects",
        ),
        (
            "duplicate_digest",
            {
                "attestation_bindings": [dict(base), dict(base)],
                "rules": [_rule("r1", _eq(ref), good_transfer)],
            },
            "duplicate attestation binding digest",
        ),
        (
            "too_many_bindings",
            {
                "attestation_bindings": [
                    _binding(synthetic, claim_id=f"claim-{i}") for i in range(17)
                ],
                "rules": [_rule("r1", _eq(ref), good_transfer)],
            },
            "too many attestation bindings",
        ),
        (
            "unbound_reference",
            _terms([base], [_rule("r1", _eq(other_ref), good_transfer)]),
            "unbound attestation reference",
        ),
        (
            "unbound_without_bindings",
            {"rules": [_rule("r1", _eq(ref), good_transfer)]},
            "unbound attestation reference",
        ),
        (
            "arithmetic_operand",
            _terms(
                [base],
                [
                    _rule(
                        "r1",
                        {
                            "op": "==",
                            "left": {"op": "add", "args": [{"var": ref}, 1]},
                            "right": "ACCEPTED",
                        },
                        good_transfer,
                    )
                ],
            ),
            "direct ==/!= operand",
        ),
        (
            "ordering_operator",
            _terms(
                [base],
                [_rule("r1", {"op": ">", "left": {"var": ref}, "right": "ACCEPTED"}, good_transfer)],
            ),
            "only supports ==/!= comparisons",
        ),
        (
            "number_operand",
            _terms(
                [base],
                [_rule("r1", {"op": "==", "left": {"var": ref}, "right": 1}, good_transfer)],
            ),
            "string constant or another attestation variable",
        ),
        (
            "cash_operand",
            _terms(
                [base],
                [
                    _rule(
                        "r1",
                        {
                            "op": "==",
                            "left": {"var": ref},
                            "right": {"var": "cash:user:alice"},
                        },
                        good_transfer,
                    )
                ],
            ),
            "string constant or another attestation variable",
        ),
        (
            "quantity_expression",
            _terms(
                [base],
                [
                    _rule(
                        "r1",
                        True,
                        [
                            {
                                "from": "user:alice",
                                "to": "user:bob",
                                "asset_type": "CASH",
                                "symbol": "CASH",
                                "quantity": {"expr": {"var": ref}},
                            }
                        ],
                    )
                ],
            ),
            "only allowed in rule.condition",
        ),
        (
            "top_level_quantity",
            _terms(
                [base],
                [_rule("r1", True, good_transfer)],
                transfers=[
                    {
                        "from": "user:alice",
                        "to": "user:bob",
                        "asset_type": "CASH",
                        "symbol": "CASH",
                        "quantity": {"var": ref},
                    }
                ],
            ),
            "only allowed in rule conditions",
        ),
        (
            "stray_memo",
            _terms(
                [base],
                [_rule("r1", True, good_transfer)],
                memo={"note": {"var": ref}},
            ),
            "only allowed in rule conditions",
        ),
        (
            "stray_schedule",
            _terms(
                [base],
                [
                    _rule(
                        "r1",
                        True,
                        good_transfer,
                        schedule={"type": "once", "note": {"var": ref}},
                    )
                ],
            ),
            "only allowed in rule.condition",
        ),
    ]

    cash_before = (env.cash("user:alice"), env.cash("user:bob"))
    for label, terms, pattern in invalid:
        cid = _create_rule_contract(
            contracts, terms=terms, title=f"invalid {label}", activate=False
        )
        ledger_before = _ledger_count()
        events_before = _contract_event_count(cid)
        with pytest.raises(ValueError, match=pattern):
            contracts.activate_contract(contract_id=cid, actor_id="user:alice")
        row = get_contract_record(cid)
        assert row.status == "SIGNED", label
        assert row.rule_state == {}, label
        assert _ledger_count() == ledger_before, label
        assert (env.cash("user:alice"), env.cash("user:bob")) == cash_before, label
        assert _contract_event_count(cid) == events_before, label
        assert _rule_events(cid) == [], label

    # Valid minimal forms activate (no resolution happens at activation).
    valid_conditions = [
        _eq(ref),
        _ne(ref, "NOT_ACCEPTED"),
        {"op": "and", "args": [_eq(ref), _ne(ref, "NOT_FOUND")]},
        {"op": "or", "args": [_eq(ref), {"op": "not", "arg": _ne(ref)}]},
        {"op": "==", "left": {"op": "var", "args": ref}, "right": "ACCEPTED"},
        {"==": [{"var": ref}, "ACCEPTED"]},  # legacy shorthand is normalised by ContractService
        {"op": "==", "left": {"var": ref}, "right": {"var": ref}},
        {"op": "==", "left": {"var": ref}, "right": {"var": other_ref}},
    ]
    for index, condition in enumerate(valid_conditions):
        terms = _terms(
            [base, other],
            [_rule(f"r_ok_{index}", condition, good_transfer)],
        )
        cid = _create_rule_contract(contracts, terms=terms, title=f"valid condition {index}")
        assert get_contract_record(cid).status == "ACTIVE", index
    # Nothing above resolved attestation or moved money.
    assert _ledger_count() == 0
    assert (env.cash("user:alice"), env.cash("user:bob")) == cash_before
    assert svc.adapter_call_count() == 0

def test_reference_budget_repeat_refs_cross_reference_and_bindings_cap(env):
    env.new_room()
    svc = env.service()
    contracts = _service()
    case_a = _issue_claim(env, svc, key="budget-a", outcome="FOUND")
    case_b = _issue_claim(env, svc, key="budget-b", outcome="FOUND")
    env.set_time(T2)
    binding_a = _binding(case_a, pinned=True, conclusions=["FOUND"])
    binding_b = _binding(case_b, pinned=True, conclusions=["FOUND"])
    ref_a, ref_b = _ref(binding_a), _ref(binding_b)

    # Comparing two attestation variables and using != / not inside the budget.
    cross_condition = {
        "op": "and",
        "args": [
            {"op": "==", "left": {"var": ref_a}, "right": {"var": ref_b}},
            _eq(ref_a),
            {"op": "not", "arg": _ne(ref_b)},
        ],
    }
    c_cross = _create_rule_contract(
        contracts,
        terms=_terms(
            [binding_a, binding_b],
            [_rule("r_cross", cross_condition, [_cash_transfer(100.0)])],
        ),
        title="cross attestation reference",
    )
    contracts.run_rules(contract_id=c_cross, actor_id="user:alice")
    ev = _rule_events(c_cross)[-1]
    assert ev["executed"] is True
    assert ev["condition_evidence"]["reads"] == [
        {"ref": ref_a, "value": "ACCEPTED"},
        {"ref": ref_b, "value": "ACCEPTED"},
    ]
    assert get_contract_record(c_cross).status == "SETTLED"
    assert (env.cash("user:alice"), env.cash("user:bob")) == (99_900.0, 100_100.0)

    # Exactly 16 repeated references in one condition: accepted at activation,
    # evaluated deterministically (reads deduplicated, 16 comparisons) and paid once.
    sixteen_refs = {
        "op": "and",
        "args": [_eq(ref_a) for _ in range(16)],
    }
    c_sixteen = _create_rule_contract(
        contracts,
        terms=_terms([binding_a], [_rule("r_many", sixteen_refs, [_cash_transfer(100.0)])]),
        title="sixteen repeated references",
    )
    contracts.run_rules(contract_id=c_sixteen, actor_id="user:alice")
    ev = _rule_events(c_sixteen)[-1]
    assert ev["executed"] is True
    assert ev["condition_evidence"]["reads"] == [{"ref": ref_a, "value": "ACCEPTED"}]
    assert len(ev["condition_evidence"]["comparisons"]) == 16
    assert get_contract_record(c_sixteen).status == "SETTLED"
    assert (env.cash("user:alice"), env.cash("user:bob")) == (99_800.0, 100_200.0)

    # 17 references in one condition: rejected before activation.
    seventeen_refs = {"op": "and", "args": [_eq(ref_a) for _ in range(17)]}
    c_seventeen = _create_rule_contract(
        contracts,
        terms=_terms([binding_a], [_rule("r_too_many", seventeen_refs, [_cash_transfer(100.0)])]),
        title="seventeen references",
        activate=False,
    )
    with pytest.raises(ValueError, match="budget exceeded"):
        contracts.activate_contract(contract_id=c_seventeen, actor_id="user:alice")
    assert get_contract_record(c_seventeen).status == "SIGNED"
    assert _rule_events(c_seventeen) == []

    # 17 bindings: rejected before activation.
    seventeen_bindings = [
        _binding(case_a, claim_id=f"missing-claim-{i}") for i in range(17)
    ]
    c_many_bindings = _create_rule_contract(
        contracts,
        terms=_terms(seventeen_bindings, [_rule("r1", True, [_cash_transfer(100.0)])]),
        title="seventeen bindings",
        activate=False,
    )
    with pytest.raises(ValueError, match="too many attestation bindings"):
        contracts.activate_contract(contract_id=c_many_bindings, actor_id="user:alice")
    assert get_contract_record(c_many_bindings).status == "SIGNED"

    # 16 bindings declared but unused: allowed; evaluation does not resolve any
    # of them (the condition is constant True) and pays normally.
    sixteen_bindings = [
        _binding(case_a, claim_id=f"missing-claim-{i}") for i in range(16)
    ]
    c_unused = _create_rule_contract(
        contracts,
        terms=_terms(sixteen_bindings, [_rule("r_true", True, [_cash_transfer(100.0)])]),
        title="sixteen unused bindings",
    )
    assert get_contract_record(c_unused).status == "ACTIVE"
    resolve_calls = []
    original_resolve = reference.resolve_binding

    def _forbidden_resolve(*args, **kwargs):
        resolve_calls.append((args, kwargs))
        raise AssertionError("unused bindings must not be resolved")

    reference.resolve_binding = _forbidden_resolve
    try:
        contracts.run_rules(contract_id=c_unused, actor_id="user:alice")
    finally:
        reference.resolve_binding = original_resolve
    assert resolve_calls == []
    assert get_contract_record(c_unused).status == "SETTLED"
    assert (env.cash("user:alice"), env.cash("user:bob")) == (99_700.0, 100_300.0)
    assert _claim_count() == 2
    assert svc.adapter_call_count() == 2  # one real investigation per case

def test_eval_and_reference_helpers_fail_closed_and_map_statuses():
    # Direct evaluator use without a rule context cannot silently turn a
    # read-only attestation variable into a number/amount.
    with pytest.raises(ValueError, match="requires the contract execution context"):
        eval_condition(_eq("attestation:abc"))
    with pytest.raises(ValueError, match="read-only strings"):
        resolve_var("attestation:abc")
    with pytest.raises(ValueError, match="read-only strings"):
        parse_transfers(
            [
                {
                    "from": "user:alice",
                    "to": "user:bob",
                    "asset_type": "CASH",
                    "symbol": "CASH",
                    "quantity": {"expr": {"var": "attestation:abc"}},
                }
            ]
        )
    with pytest.raises(ValueError, match="direct ==/!= operands"):
        eval_condition(
            {
                "op": "==",
                "left": {"op": "add", "args": [{"var": "attestation:abc"}, 1]},
                "right": "ACCEPTED",
            }
        )

    # An empty binding map fails closed; a zero budget fails closed.
    empty_ctx = att_refs.AttestationEvaluationContext(
        contract_id="c", as_of=T2, bindings={}
    )
    with pytest.raises(ValueError, match="unbound attestation reference"):
        att_refs.evaluate_ref("attestation:abc", empty_ctx)
    zero_budget_ctx = att_refs.AttestationEvaluationContext(
        contract_id="c", as_of=T2, bindings={}, max_refs=0
    )
    with pytest.raises(ValueError, match="budget exceeded"):
        att_refs.evaluate_ref("attestation:abc", zero_budget_ctx)
    with pytest.raises(ValueError, match="only be evaluated inside contract rule execution"):
        att_refs.evaluate_ref("attestation:abc", None)

    # Reference result -> closed status set mapping (documented in the module).
    assert att_refs.attestation_status_for_result({"resolved": True, "accepted": True}) == "ACCEPTED"
    assert att_refs.attestation_status_for_result({"resolved": True, "accepted": False}) == "NOT_ACCEPTED"
    for raw in ("NOT_YET_ISSUED", "NOT_FOUND", "MISMATCH", "NOT_ACCESSIBLE"):
        assert (
            att_refs.attestation_status_for_result(
                {"resolved": False, "accepted": False, "status": raw}
            )
            == raw
        )
    assert att_refs.attestation_status_for_result({"resolved": False, "status": "WEIRD"}) == "NOT_ACCEPTED"
    assert att_refs.attestation_status_for_result({"resolved": False}) == "NOT_ACCEPTED"
    with pytest.raises(ValueError, match="malformed result"):
        att_refs.attestation_status_for_result(None)

    # Operand spellings accepted by the validator/evaluator.
    for operand in (
        {"var": "attestation:abc"},
        {"op": "var", "args": "attestation:abc"},
        {"op": "var", "args": ["attestation:abc"]},
        {"op": "var", "args": {"var": "attestation:abc"}},
    ):
        assert att_refs.attestation_ref_of_operand(operand) == "attestation:abc"
    assert att_refs.attestation_ref_of_operand({"var": "cash:user:alice"}) is None
    assert att_refs.attestation_ref_of_operand("attestation:abc") is None

    # 16 bindings are allowed; 17 are rejected by the pure declaration check.
    synthetic = _synthetic_case()
    allowed = att_refs.declared_bindings(
        {"attestation_bindings": [_binding(synthetic, claim_id=f"c-{i}") for i in range(16)]}
    )
    assert len(allowed) == 16
    assert att_refs.declared_bindings({}) == {}
    assert att_refs.declared_bindings({"attestation_bindings": []}) == {}
    with pytest.raises(ValueError, match="too many attestation bindings"):
        att_refs.declared_bindings(
            {"attestation_bindings": [_binding(synthetic, claim_id=f"c-{i}") for i in range(17)]}
        )

# ---------------------------------------------------------------------------
# 5. Wrong case / claim / window / protocol / period and not-yet-issued
# ---------------------------------------------------------------------------


def test_wrong_targets_are_not_accepted_and_unissued_waits_for_issue_time(env):
    env.new_room()
    svc = env.service()
    contracts = _service()
    env.set_time(T1)
    case = _open_exception_case(env, svc, key="targets-1", outcome="FOUND")
    # A second real case with no claims yet (opened in the same window).
    other_case_id = open_case(
        svc,
        request=base_request(
            mode="EXCEPTION",
            fee=0.0,
            challenge_window_seconds=600,
            object_ref="contract:other",
        ),
        request_key="targets-other-case",
        now=T1,
    )
    case = _tick_issue(env, svc, case, key="targets-1")
    old_claim = case["claim_id"]
    env.set_time(T2)

    def _b(**overrides):
        return _binding(case, pinned=True, conclusions=["FOUND"], **overrides)

    wrong_bindings = [
        ("unknown_case", _b(case_id="no-such-case"), "NOT_FOUND"),
        ("other_case_without_claim", _b(case_id=other_case_id), "NOT_FOUND"),
        ("unknown_claim", _b(claim_id="no-such-claim"), "NOT_FOUND"),
        ("wrong_window", _b(observation_start=T1, observation_end=T2), "NOT_FOUND"),
        ("wrong_protocol", _b(protocol_version="attest-v2"), "NOT_FOUND"),
        ("wrong_period", _b(period_index=0), "NOT_FOUND"),
    ]
    cash_before = _cash_pair(env)
    for label, binding, expected in wrong_bindings:
        ref = _ref(binding)
        cid = _create_rule_contract(
            contracts,
            terms=_terms([binding], [_rule("r1", _eq(ref), [_cash_transfer(100.0)])]),
            title=f"wrong target {label}",
        )
        contracts.run_rules(contract_id=cid, actor_id="user:alice")
        ev = _rule_events(cid)[-1]
        assert ev["evaluated"] is True and ev["executed"] is False, label
        assert ev["condition_evidence"]["reads"] == [{"ref": ref, "value": expected}], label
        assert ev["condition_evidence"]["result"] is False, label
        row = get_contract_record(cid)
        assert row.status == "ACTIVE" and row.rule_state == {}, label
        assert _ledger_count() == 0, label
        assert _cash_pair(env) == cash_before, label
        # The failure receipt names only the digest/status, never a claim/material.
        evidence_text = json.dumps(ev["condition_evidence"], ensure_ascii=False)
        for forbidden in (old_claim, case["case_id"], other_case_id, case["material_id"], case["secret"]):
            assert forbidden not in evidence_text, label

    # Control: the exactly matching binding is ACCEPTED and pays once.
    control_binding = _b()
    control_ref = _ref(control_binding)
    control_cid = _create_rule_contract(
        contracts,
        terms=_terms([control_binding], [_rule("r1", _eq(control_ref), [_cash_transfer(100.0)])]),
        title="matching target control",
    )
    contracts.run_rules(contract_id=control_cid, actor_id="user:alice")
    ev = _rule_events(control_cid)[-1]
    assert ev["executed"] is True
    assert ev["condition_evidence"]["reads"] == [{"ref": control_ref, "value": "ACCEPTED"}]
    assert get_contract_record(control_cid).status == "SETTLED"
    assert _cash_pair(env) == (99_900.0, 100_100.0)

    # A pinned claim that exists in the store but is issued AFTER the evaluation
    # time is NOT_YET_ISSUED: no payment at the old view; once the economic
    # clock reaches the issue time the same run pays.
    unissued_cid = _create_rule_contract(
        contracts,
        terms=_terms([control_binding], [_rule("r_unissued", _eq(control_ref), [_cash_transfer(100.0)])]),
        title="pinned claim not yet issued",
    )
    env.set_time(T1)  # before the T1_30 issue time
    contracts.run_rules(contract_id=unissued_cid, actor_id="user:alice")
    unissued_event = _rule_events(unissued_cid)[-1]
    assert unissued_event["executed"] is False
    assert unissued_event["condition_evidence"]["reads"] == [
        {"ref": control_ref, "value": "NOT_YET_ISSUED"}
    ]
    assert get_contract_record(unissued_cid).status == "ACTIVE"
    assert get_contract_record(unissued_cid).rule_state == {}
    assert _cash_pair(env) == (99_900.0, 100_100.0)
    assert _ledger_count() == 2
    env.set_time(T2)
    contracts.run_rules(contract_id=unissued_cid, actor_id="user:alice")
    issued_event = _rule_events(unissued_cid)[-1]
    assert issued_event["executed"] is True
    assert issued_event["condition_evidence"]["reads"] == [
        {"ref": control_ref, "value": "ACCEPTED"}
    ]
    assert get_contract_record(unissued_cid).status == "SETTLED"
    assert _cash_pair(env) == (99_800.0, 100_200.0)

    assert svc.adapter_call_count() == 1
    assert _claim_count() == 1

    # Old-event degradation: stripping condition evidence from the unissued
    # receipt makes the status unknown rather than replaying current state.
    rows = _rule_event_rows(unissued_cid)
    event_id, payload = rows[0]  # the T1 NOT_YET_ISSUED attempt
    stripped = dict(payload)
    stripped.pop("condition_evidence", None)
    conn = get_connection()
    with conn:
        conn.execute(
            "UPDATE events SET payload_json = ? WHERE event_id = ?",
            (json.dumps(stripped, ensure_ascii=False), event_id),
        )
    legacy = explain_contract_execution(
        unissued_cid, observer="user:alice", execution_event_id=event_id
    )
    assert legacy["status"] == "ok"
    assert legacy["condition"]["result"] is False
    assert legacy["condition"]["evidence_status"] == "missing"
    assert legacy["condition"]["recorded_reads"] == []
    assert legacy["condition"]["recorded_comparisons"] == []
    legacy_text = json.dumps(legacy["condition"], ensure_ascii=False)
    # The old receipt never fabricates a recorded status (the constant
    # "ACCEPTED" may still appear as part of the contract's own expression).
    assert "NOT_YET_ISSUED" not in legacy_text
    readings_for_ref = [i for i in legacy["condition"]["readings"] if i.get("ref") == control_ref]
    assert readings_for_ref and readings_for_ref[0]["value"] is None
    assert readings_for_ref[0]["value_status"] == "unknown"

# ---------------------------------------------------------------------------
# 6. Tampered terms, mismatched resolution, technical failure, rollback
# ---------------------------------------------------------------------------


def test_tampered_terms_binding_mismatch_and_technical_failure_fail_closed(env):
    env.new_room()
    svc = env.service()
    contracts = _service()
    case = _issue_claim(env, svc, key="tamper-1", outcome="FOUND")
    env.set_time(T2)
    binding = _binding(case, pinned=True, conclusions=["FOUND"])
    ref = _ref(binding)
    terms = _terms([binding], [_rule("r1", _eq(ref), [_cash_transfer(100.0)])])
    cid = _create_rule_contract(contracts, terms=terms, title="tamper target contract")
    original_terms = json.loads(get_contract_record(cid).terms_json)
    now_dt = datetime.fromisoformat(T2)

    def _tamper(new_terms):
        save_contract_terms(cid, new_terms, now=now_dt)

    def _restore():
        save_contract_terms(cid, original_terms, now=now_dt)

    # 1) Condition digest changed to a digest that is not listed: unbound reject.
    other_binding = _binding(case, pinned=True, conclusions=["FOUND"], accept_corrections=True)
    tampered = json.loads(json.dumps(original_terms))
    tampered["rules"][0]["condition"] = _eq(_ref(other_binding))
    _tamper(tampered)
    cash_before = _cash_pair(env)
    with pytest.raises(ValueError, match="unbound attestation reference"):
        contracts.run_rules(contract_id=cid, actor_id="user:alice")
    assert _ledger_count() == 0 and _cash_pair(env) == cash_before
    assert _rule_events(cid) == []
    row = get_contract_record(cid)
    assert row.status == "ACTIVE" and row.rule_state == {}
    _restore()

    # 2) Bindings removed while the condition still references a digest: reject.
    tampered = json.loads(json.dumps(original_terms))
    tampered.pop("attestation_bindings")
    _tamper(tampered)
    with pytest.raises(ValueError, match="unbound attestation reference"):
        contracts.run_rules(contract_id=cid, actor_id="user:alice")
    assert _ledger_count() == 0 and _cash_pair(env) == cash_before
    assert _rule_events(cid) == []
    assert get_contract_record(cid).status == "ACTIVE"
    _restore()

    # 3) Binding tampered (new digest) while the condition keeps the old digest.
    tampered = json.loads(json.dumps(original_terms))
    tampered["attestation_bindings"] = [
        _binding(case, pinned=True, conclusions=["FOUND"], observation_end=T2)
    ]
    _tamper(tampered)
    with pytest.raises(ValueError, match="unbound attestation reference"):
        contracts.run_rules(contract_id=cid, actor_id="user:alice")
    assert _ledger_count() == 0 and _cash_pair(env) == cash_before
    assert _rule_events(cid) == []
    assert get_contract_record(cid).status == "ACTIVE"
    _restore()

    # 4) Binding and condition digest changed together to a valid-but-wrong
    # target: passes validation, resolves NOT_FOUND, condition false, no pay.
    wrong_binding = _binding(
        case, pinned=True, conclusions=["FOUND"], case_id="no-such-case"
    )
    wrong_ref = _ref(wrong_binding)
    _tamper(
        {
            "attestation_bindings": [wrong_binding],
            "rules": [_rule("r1", _eq(wrong_ref), [_cash_transfer(100.0)])],
        }
    )
    contracts.run_rules(contract_id=cid, actor_id="user:alice")
    ev = _rule_events(cid)[-1]
    assert ev["evaluated"] is True and ev["executed"] is False
    assert ev["condition_evidence"]["reads"] == [{"ref": wrong_ref, "value": "NOT_FOUND"}]
    assert _ledger_count() == 0 and _cash_pair(env) == cash_before
    row = get_contract_record(cid)
    assert row.status == "ACTIVE" and row.rule_state == {}
    _restore()

    # 5) Multi-rule atomicity: r1 would pay 50 before r2 reads attestation; a
    # reference-layer failure must roll back r1's payment, event and rule state.
    c2_terms = _terms(
        [binding],
        [
            _rule("r_plain", True, [_cash_transfer(50.0)]),
            _rule("r_att", _eq(ref), [_cash_transfer(60.0)]),
        ],
    )
    c2 = _create_rule_contract(contracts, terms=c2_terms, title="rollback contract")
    original_resolve = reference.resolve_binding
    resolve_calls: list[tuple[object, dict]] = []

    def failing_resolve(binding_arg, **kwargs):
        resolve_calls.append((binding_arg, kwargs))
        raise RuntimeError("injected attestation read failure")

    reference.resolve_binding = failing_resolve
    try:
        with pytest.raises(RuntimeError, match="injected attestation read failure"):
            contracts.run_rules(contract_id=c2, actor_id="user:alice")
    finally:
        reference.resolve_binding = original_resolve
    assert resolve_calls
    assert resolve_calls[0][1]["observer_id"] is None
    assert resolve_calls[0][1]["contract_id"] == c2
    assert resolve_calls[0][0] == reference.normalize_binding(binding)
    assert resolve_calls[0][1]["as_of"].isoformat() == T2
    assert _ledger_count() == 0 and _cash_pair(env) == cash_before
    assert _rule_events(c2) == []
    row = get_contract_record(c2)
    assert row.status == "ACTIVE" and row.rule_state == {}

    # Recovery: the same call now pays both rules exactly once and settles.
    contracts.run_rules(contract_id=c2, actor_id="user:alice")
    events = _rule_events(c2)
    assert [e["rule_id"] for e in events] == ["r_plain", "r_att"]
    assert [e["executed"] for e in events] == [True, True]
    assert events[0]["condition_evidence"] == {"result": True}
    assert events[1]["condition_evidence"]["reads"] == [{"ref": ref, "value": "ACCEPTED"}]
    row = get_contract_record(c2)
    assert row.status == "SETTLED"
    assert row.rule_state["r_plain"]["runs"] == 1 and row.rule_state["r_att"]["runs"] == 1
    assert _cash_pair(env) == (99_890.0, 100_110.0)

    # 6) A reference layer that claims ACCEPTED but returns a different binding
    # (or omits it / returns garbage) must be rejected, never trusted.
    c3 = _create_rule_contract(contracts, terms=terms, title="resolution mismatch contract")
    other_canonical = reference.normalize_binding(other_binding)
    fake_results = [
        (
            "different binding",
            {"resolved": True, "accepted": True, "binding": other_canonical, "status": "ACTIVE"},
        ),
        (
            "omitted the resolved binding",
            {"resolved": True, "accepted": True, "status": "ACTIVE"},
        ),
        ("malformed result", None),
    ]
    for pattern, fake_result in fake_results:
        def _fake(*args, _result=fake_result, **kwargs):
            return _result

        reference.resolve_binding = _fake
        events_before = _contract_event_count(c3)
        cash_before = _cash_pair(env)
        ledger_before = _ledger_count()
        try:
            with pytest.raises(ValueError, match=pattern):
                contracts.run_rules(contract_id=c3, actor_id="user:alice")
        finally:
            reference.resolve_binding = original_resolve
        assert _ledger_count() == ledger_before and _cash_pair(env) == cash_before
        assert _contract_event_count(c3) == events_before
        row = get_contract_record(c3)
        assert row.status == "ACTIVE" and row.rule_state == {}

    # Real resolution afterwards pays exactly once.
    contracts.run_rules(contract_id=c3, actor_id="user:alice")
    ev = _rule_events(c3)[-1]
    assert ev["executed"] is True
    assert ev["condition_evidence"]["reads"] == [{"ref": ref, "value": "ACCEPTED"}]
    assert get_contract_record(c3).status == "SETTLED"
    assert _cash_pair(env) == (99_790.0, 100_210.0)
    assert svc.adapter_call_count() == 1

# ---------------------------------------------------------------------------
# 7. Real scheduler path: skip until issued, pay once, failure rollback
# ---------------------------------------------------------------------------


def test_scheduled_rule_executes_attestation_condition_once_and_recovers(env):
    env.new_room()
    svc = env.service()
    contracts = _service()
    env.set_time(T1)
    case = _open_exception_case(env, svc, key="sched-1", outcome="FOUND")
    binding = {
        "case_id": case["case_id"],
        "observation_start": T1,
        "observation_end": T1_30,
        "protocol_version": PROTOCOL,
        "accept_corrections": False,
        "accepted_conclusions": ["FOUND"],
    }
    ref = _ref(binding)
    terms = _terms([binding], [_rule("r1", _eq(ref), [_cash_transfer(100.0)])])
    policy = {"run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "SCHEDULED"}}
    cid = _create_rule_contract(
        contracts, terms=terms, title="scheduled attestation contract", trigger_policy=policy
    )
    cid_fail = _create_rule_contract(
        contracts, terms=terms, title="scheduled failure contract", trigger_policy=policy
    )
    scheduler = ContractRuleScheduler(
        contract_service=contracts, batch_size=50, max_concurrency=5
    )
    ids = scheduler._fetch_active_contracts_with_rules(limit=50)
    assert {cid, cid_fail} <= set(ids)

    # Before the statement is issued: scheduled false condition writes no event
    # (per-tick receipts are suppressed) and pays nothing.
    stats = asyncio.run(scheduler._run_batch([cid], asyncio.Semaphore(1)))
    assert stats["candidates"] == 1 and stats["completed"] == 1 and stats["failed"] == 0
    assert _rule_events(cid) == []
    assert _cash_pair(env) == (100_000.0, 100_000.0)
    row = get_contract_record(cid)
    assert row.status == "ACTIVE" and row.rule_state == {}
    assert svc.adapter_call_count() == 0

    # Real investigation issues FOUND (one adapter call, not from the contract).
    case = _tick_issue(env, svc, case, key="sched-1")
    assert svc.adapter_call_count() == 1

    # Next scheduler batch pays exactly once via system:tick.
    stats = asyncio.run(scheduler._run_batch([cid], asyncio.Semaphore(1)))
    assert stats["completed"] == 1 and stats["failed"] == 0
    events = _rule_events(cid)
    assert len(events) == 1 and events[0]["executed"] is True
    assert events[0]["condition_evidence"]["reads"] == [{"ref": ref, "value": "ACCEPTED"}]
    row = get_contract_record(cid)
    assert row.status == "SETTLED" and row.rule_state["r1"]["runs"] == 1
    assert _cash_pair(env) == (99_900.0, 100_100.0)

    # Repeated scheduler batch does not pay or append again.
    stats = asyncio.run(scheduler._run_batch([cid], asyncio.Semaphore(1)))
    assert stats["completed"] == 1
    assert len(_rule_events(cid)) == 1
    assert _cash_pair(env) == (99_900.0, 100_100.0)
    assert svc.adapter_call_count() == 1

    # Technical failure in the real scheduler: failed counted, no payment/event/
    # state change; retry after recovery pays once.
    original_resolve = reference.resolve_binding

    def failing_resolve(*args, **kwargs):
        raise RuntimeError("injected scheduled attestation failure")

    reference.resolve_binding = failing_resolve
    try:
        stats = asyncio.run(scheduler._run_batch([cid_fail], asyncio.Semaphore(1)))
    finally:
        reference.resolve_binding = original_resolve
    assert stats["candidates"] == 1 and stats["completed"] == 0 and stats["failed"] == 1
    assert _rule_events(cid_fail) == []
    assert _cash_pair(env) == (99_900.0, 100_100.0)
    row = get_contract_record(cid_fail)
    assert row.status == "ACTIVE" and row.rule_state == {}

    stats = asyncio.run(scheduler._run_batch([cid_fail], asyncio.Semaphore(1)))
    assert stats["completed"] == 1 and stats["failed"] == 0
    events = _rule_events(cid_fail)
    assert len(events) == 1 and events[0]["executed"] is True
    assert get_contract_record(cid_fail).status == "SETTLED"
    assert _cash_pair(env) == (99_800.0, 100_200.0)
    assert svc.adapter_call_count() == 1

# ---------------------------------------------------------------------------
# 13. Existing debit authorization / trigger authorization is unchanged
# ---------------------------------------------------------------------------


def test_attestation_condition_does_not_bypass_debit_authorization(env):
    env.new_room()
    svc = env.service()
    contracts = _service()
    case = _issue_claim(env, svc, key="auth-1", outcome="FOUND")
    env.set_time(T2)
    binding = _binding(case, pinned=True, conclusions=["FOUND"])
    ref = _ref(binding)
    terms = _terms([binding], [_rule("r1", _eq(ref), [_cash_transfer(100.0)])])
    # The payer's controller (`user:alice`) has not signed; only the payee did.
    cid = _create_rule_contract(
        contracts,
        terms=terms,
        parties=["user:alice", "user:bob"],
        required_signers=["user:bob"],
        signers=["user:bob"],
        creator="user:bob",
        title="attestation with unsigned payer",
        activate=False,
    )
    assert get_contract_record(cid).status == "SIGNED"
    with pytest.raises(ValueError, match="debit authorization missing"):
        contracts.activate_contract(contract_id=cid, actor_id="user:bob")
    assert get_contract_record(cid).status == "SIGNED"
    assert _ledger_count() == 0 and _cash_pair(env) == (100_000.0, 100_000.0)
    assert _rule_events(cid) == []

    # Once the payer's controller signs too, the same attestation clause
    # activates and pays normally.
    contracts.sign_contract(contract_id=cid, signer="user:alice")
    contracts.activate_contract(contract_id=cid, actor_id="user:bob")
    assert get_contract_record(cid).status == "ACTIVE"
    contracts.run_rules(contract_id=cid, actor_id="user:bob")
    ev = _rule_events(cid)[-1]
    assert ev["executed"] is True
    assert ev["condition_evidence"]["reads"] == [{"ref": ref, "value": "ACCEPTED"}]
    assert get_contract_record(cid).status == "SETTLED"
    assert _cash_pair(env) == (99_900.0, 100_100.0)
    assert svc.adapter_call_count() == 1
