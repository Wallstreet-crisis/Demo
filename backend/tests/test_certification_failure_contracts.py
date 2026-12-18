"""P0.3: certification computation failures must defer dependent contract rules.

Scenario: a certification case's result for this cycle is *unknown* because a
local system computation failed (single-case tick exception, adapter failure
pending retry, challenge review/finalisation exception, or a whole tick crash).
A contract that waits for that result must not evaluate against a fabricated
``NOT_FOUND`` / stale conclusion (which would pay on "not ACCEPTED" or default
the contract).  Fixed historical versions that do not wait for new results keep
their existing semantics, and unrelated contracts/rules continue.

All tests use isolated real SQLite rooms, the real ``AttestationService`` /
``ContractService`` / ``ContractRuleScheduler`` and the real offline
deterministic adapter (or a failure-injecting spy at the adapter boundary).
No default room database, network or online model is touched.
"""

from __future__ import annotations

import json

import pytest

from attestation_fixture import (  # noqa: F401
    SpyAdapter,
    T1,
    T1_30,
    T2,
    base_request,
    env,
    open_case,
)

from certification_failure_support import (
    BOND,
    CHALLENGE_POLICY,
    CLIENT,
    SUBJECT,
    T1_31,
    T1_35,
    T1_36,
    T1_37,
    T1_40,
    T2_1,
    _cash,
    _deferred,
    _one_rule_contract,
    _periodic_binding,
    _periodic_case,
    _plain_rule_contract,
    _submit_material,
)

from attestation_contract_reference_support import (
    _binding,
    _cash_transfer,
    _claim_count,
    _create_rule_contract,
    _eq,
    _ledger_count,
    _ledger_for_event,
    _ne,
    _ref,
    _rule,
    _rule_events,
    _service,
    _terms,
)

from ifrontier.infra.sqlite import attestations as attestation_store
from ifrontier.infra.sqlite.db import close_connection, get_connection


@pytest.fixture(autouse=True)
def _isolate_p0_3_environment(tmp_path, monkeypatch):
    """Explicitly isolate room data/global studio DB for these real-service tests.

    ``attestation_fixture.env`` already patches ``_get_db_path`` and the room
    meta paths; the env vars are an extra guard so no path here can fall back
    to the repository's ``backend/data`` or ``global_studio.db``.
    """

    monkeypatch.setenv("IF_ROOM_DATA_ROOT", str(tmp_path / "rooms"))
    monkeypatch.setenv("IF_GLOBAL_STUDIO_DB", str(tmp_path / "global_studio.db"))
    yield


# ---------------------------------------------------------------------------
# 1. Adapter failure pending retry must not pay on a "not ACCEPTED" condition
# ---------------------------------------------------------------------------


def test_adapter_failure_defers_dependent_rules_and_recovers_once(env):
    env.new_room()
    spy = SpyAdapter(fail_first=1)
    svc = env.service(adapters={"offline:deterministic": spy})
    contracts = _service()
    env.set_time(T1)
    case_id = _periodic_case(env, svc, key="adapter-fail", miss_after=600)
    _submit_material(svc, case_id, key="adapter-fail", signals=["violation"])
    binding = _periodic_binding(case_id, period_index=0, window_start=T1, window_end=T1_30)
    ref = _ref(binding)

    c_not_accepted = _one_rule_contract(
        contracts,
        binding=binding,
        condition=_ne(ref, "ACCEPTED"),
        quantity=100.0,
        title="pays when not accepted (must not pay on failure)",
    )
    c_accepted = _one_rule_contract(
        contracts,
        binding=binding,
        condition=_eq(ref, "ACCEPTED"),
        quantity=100.0,
        title="pays when accepted (must wait for the real result)",
    )

    # Period 0 ends at 10:30; miss deadline is 10:40, so the failed attempt has
    # a retry window and no statement exists yet.
    env.set_time(T1_30)
    report = svc.tick(now=T1_30)
    assert report["errors"] == []  # an adapter failure is not a tick exception
    assert report["reports_issued"] == [] and report["missing_reports"] == []
    assert svc.adapter_call_count(case_id=case_id) == 1
    assert _claim_count() == 0

    # Manual rule execution: the failed case is pending, so neither contract
    # may evaluate a fabricated NOT_FOUND.  The "!= ACCEPTED" contract must not
    # pay; the "== ACCEPTED" contract must record a deferral, not "condition false".
    contracts.run_rules(contract_id=c_not_accepted, actor_id="user:alice")
    contracts.run_rules(contract_id=c_accepted, actor_id="user:alice")
    not_accepted_events = _rule_events(c_not_accepted)
    accepted_events = _rule_events(c_accepted)
    # Economics first: neither contract may have paid on the failed computation
    # ("!= ACCEPTED" would have been true against a fabricated NOT_FOUND).
    assert (_cash(env, "user:alice"), _cash(env, "user:bob")) == (100_000.0, 100_000.0)
    assert _ledger_count() == 0
    assert all(event.get("executed") is not True for event in not_accepted_events)
    assert _deferred(not_accepted_events), not_accepted_events
    assert _deferred(accepted_events), accepted_events
    for event in list(not_accepted_events) + list(accepted_events):
        assert event.get("evaluated") is not True
        assert "condition_evidence" in event
        evidence = event["condition_evidence"]
        assert evidence.get("deferred") is True
        assert evidence.get("defer_reason") == "attestation_computation_pending"
        safe_text = json.dumps(event, ensure_ascii=False)
        assert case_id not in safe_text
        assert "SECRET-WORKING-PAPER" not in safe_text
    # Explanation sees the manual deferral receipt and stays redacted/safe.
    from ifrontier.services.economic_explain import explain_contract_execution

    explanation = explain_contract_execution(
        c_not_accepted, observer="user:alice", rule_id="r1"
    )
    assert explanation["status"] == "ok"
    assert explanation["execution"]["evaluated"] is False
    assert explanation["execution"]["executed"] is False
    assert explanation["execution"]["reason"] == "attestation pending"
    assert explanation["condition"]["result"] is None
    explanation_text = json.dumps(explanation, ensure_ascii=False)
    # Contract terms (including the binding's case_id, known to the parties)
    # are part of the existing explanation; the condition/evidence block must
    # not add case/claim/material identifiers.
    assert case_id not in json.dumps(explanation["condition"], ensure_ascii=False)
    assert "SECRET-WORKING-PAPER" not in explanation_text
    assert report.get("pending_failures"), report
    pending_entry = report["pending_failures"][0]
    assert pending_entry["case_id"] == case_id
    assert pending_entry["stage"] == "report" and pending_entry["period_index"] == 0
    assert pending_entry["error"] == "RuntimeError"  # class only, no material
    assert "SECRET-WORKING-PAPER" not in json.dumps(report, ensure_ascii=False)

    # Repeating a manual trigger while the failure is pending keeps the legacy
    # manual-receipt semantics (one receipt per trigger), still with no pay.
    contracts.run_rules(contract_id=c_accepted, actor_id="user:alice")
    accepted_events = _rule_events(c_accepted)
    assert len(accepted_events) == 2 and len(_deferred(accepted_events)) == 2
    assert all(e["executed"] is False and e["runs_before"] == 0 for e in accepted_events)
    assert (_cash(env, "user:alice"), _cash(env, "user:bob")) == (100_000.0, 100_000.0)

    # Retry after the transient failure: the real FOUND result is issued once.
    env.set_time(T1_31)
    recovered = svc.tick(now=T1_31)
    assert recovered["errors"] == [] and recovered.get("pending_failures") == []
    assert [item["case_id"] for item in recovered["reports_issued"]] == [case_id]
    assert svc.adapter_call_count(case_id=case_id) == 2
    claims = svc.list_claims(CLIENT, case_id, as_of=T1_31)
    assert len(claims) == 1 and claims[0]["conclusion"] == "FOUND"
    assert claims[0]["period_index"] == 0

    # The following contracts now evaluate the real result: "!= ACCEPTED" is
    # false (never pays); "== ACCEPTED" executes exactly once.
    contracts.run_rules(contract_id=c_not_accepted, actor_id="user:alice")
    contracts.run_rules(contract_id=c_accepted, actor_id="user:alice")
    not_after = _rule_events(c_not_accepted)
    acc_after = _rule_events(c_accepted)
    assert [e["executed"] for e in not_after] == [False, False]
    assert not_after[-1]["evaluated"] is True
    assert not_after[-1]["reason"] == "condition false"
    assert not_after[-1]["condition_evidence"]["reads"] == [{"ref": ref, "value": "ACCEPTED"}]
    assert [e["executed"] for e in acc_after] == [False, False, True]
    executed = acc_after[-1]
    assert executed["runs_before"] == 0 and executed["runs_after"] == 1
    assert executed["completes_contract"] is True
    assert executed["condition_evidence"]["reads"] == [{"ref": ref, "value": "ACCEPTED"}]
    assert _ledger_for_event(executed["settlement_event_id"]) == [
        ("user:alice", -100.0),
        ("user:bob", 100.0),
    ]
    assert (_cash(env, "user:alice"), _cash(env, "user:bob")) == (99_900.0, 100_100.0)

    # Repeating ticks / manual runs and restarting the service never pays twice.
    before = _ledger_count()
    for _ in range(2):
        svc.tick(now=T1_31)
        contracts.run_rules(contract_id=c_accepted, actor_id="user:alice")
        contracts.run_rules(contract_id=c_not_accepted, actor_id="user:alice")
    assert _ledger_count() == before
    close_connection(env.rooms[-1])
    restarted = env.service(adapters={"offline:deterministic": SpyAdapter()})
    env.set_time(T1_31)
    restarted.tick(now=T1_31)
    contracts.run_rules(contract_id=c_accepted, actor_id="user:alice")
    assert _ledger_count() == before
    assert (_cash(env, "user:alice"), _cash(env, "user:bob")) == (99_900.0, 100_100.0)


# ---------------------------------------------------------------------------
# 2. Single-case tick exception: only its dependents defer; others continue
# ---------------------------------------------------------------------------


def test_single_case_tick_exception_only_defers_dependent_rules(env, monkeypatch):
    env.new_room()
    svc = env.service()
    contracts = _service()
    env.set_time(T1)

    bad_case = _periodic_case(env, svc, key="bad-case", miss_after=600)
    good_case = _periodic_case(env, svc, key="good-case", miss_after=600)
    _submit_material(svc, bad_case, key="bad-case", signals=["violation"])
    _submit_material(svc, good_case, key="good-case", signals=["violation"])

    bad_binding = _periodic_binding(bad_case, period_index=0)
    good_binding = _periodic_binding(good_case, period_index=0)
    bad_ref = _ref(bad_binding)
    good_ref = _ref(good_binding)

    c_bad_not = _one_rule_contract(
        contracts, binding=bad_binding, condition=_ne(bad_ref, "ACCEPTED"), title="bad not accepted"
    )
    c_bad_acc = _one_rule_contract(
        contracts, binding=bad_binding, condition=_eq(bad_ref, "ACCEPTED"), title="bad accepted"
    )
    c_good = _one_rule_contract(
        contracts, binding=good_binding, condition=_eq(good_ref, "ACCEPTED"), title="good accepted"
    )

    # One contract with two independent rules: one depends on the failed case,
    # the other depends on the healthy case.  Only the bad rule must defer.
    mixed_terms = _terms(
        [bad_binding, good_binding],
        [
            _rule("r_bad", _ne(bad_ref, "ACCEPTED"), [_cash_transfer(10.0)]),
            _rule("r_good", _eq(good_ref, "ACCEPTED"), [_cash_transfer(10.0)]),
        ],
    )
    c_mixed = _create_rule_contract(
        contracts, terms=mixed_terms, title="mixed rules"
    )

    original_tick_case = svc._tick_case
    state = {"fail_bad": True}

    def flaky_tick_case(case, now_dt, now_iso, report, *, service_cache=None):
        if case["case_id"] == bad_case and state["fail_bad"]:
            raise RuntimeError("simulated per-case computation failure")
        return original_tick_case(
            case, now_dt, now_iso, report, service_cache=service_cache
        )

    monkeypatch.setattr(svc, "_tick_case", flaky_tick_case)

    env.set_time(T1_30)
    report = svc.tick(now=T1_30)

    # Manual runs: bad-dependent rules defer; the healthy contract and the
    # independent rule of the mixed contract execute normally.
    for cid in (c_bad_not, c_bad_acc, c_good, c_mixed):
        contracts.run_rules(contract_id=cid, actor_id="user:alice")

    bad_not_events = _rule_events(c_bad_not)
    bad_acc_events = _rule_events(c_bad_acc)
    good_events = _rule_events(c_good)
    mixed_events = _rule_events(c_mixed)
    # Only the healthy contract and the healthy mixed rule may pay; the bad
    # contract ("!= ACCEPTED") must not pay on the failed computation.
    assert (_cash(env, "user:alice"), _cash(env, "user:bob")) == (99_890.0, 100_110.0)
    assert _deferred(bad_not_events) and bad_not_events[-1]["executed"] is False
    assert _deferred(bad_acc_events) and bad_acc_events[-1]["executed"] is False
    assert good_events[-1]["executed"] is True
    assert good_events[-1]["condition_evidence"]["reads"] == [
        {"ref": good_ref, "value": "ACCEPTED"}
    ]
    by_rule = {event["rule_id"]: event for event in mixed_events}
    assert set(by_rule) == {"r_bad", "r_good"}
    assert _deferred([by_rule["r_bad"]]) and by_rule["r_bad"]["executed"] is False
    assert by_rule["r_good"]["executed"] is True
    # The local exception is reported but the healthy case and tick still commit.
    assert [(e["case_id"], e.get("stage")) for e in report["errors"]] == [
        (bad_case, "case")
    ]
    assert [item["case_id"] for item in report["reports_issued"]] == [good_case]
    assert svc.adapter_call_count(case_id=good_case) == 1
    assert svc.adapter_call_count(case_id=bad_case) == 0
    assert _claim_count() == 1
    # The local exception is persisted as a synthetic case-tick failure marker
    # (reusing attestation_decisions); the healthy case has none.
    failure_row = attestation_store.get_row(
        attestation_store.TABLE_DECISIONS,
        "decision_key",
        f"failure:{bad_case}:tick",
    )
    assert failure_row is not None
    assert failure_row["status"] == "FAILED" and failure_row["decision_type"] == "TICK"
    assert failure_row["case_id"] == bad_case and failure_row["adapter_id"] == "system:tick"
    assert (
        attestation_store.get_row(
            attestation_store.TABLE_DECISIONS,
            "decision_key",
            f"failure:{good_case}:tick",
        )
        is None
    )
    # Deferred rules did not increment runs or settle their contracts.
    mixed_row = get_connection().execute(
        "SELECT rule_state_json, status FROM contracts WHERE contract_id = ?", (c_mixed,)
    ).fetchone()
    assert mixed_row["status"] == "ACTIVE"
    assert json.loads(mixed_row["rule_state_json"])["r_good"]["runs"] == 1
    assert "r_bad" not in json.loads(mixed_row["rule_state_json"])

    # Recovery: the bad case now issues its real FOUND statement.
    state["fail_bad"] = False
    env.set_time(T1_31)
    recovered = svc.tick(now=T1_31)
    assert recovered["errors"] == []
    assert [item["case_id"] for item in recovered["reports_issued"]] == [bad_case]
    bad_claims = svc.list_claims(CLIENT, bad_case, as_of=T1_31)
    assert len(bad_claims) == 1 and bad_claims[0]["conclusion"] == "FOUND"
    failure_row_after = attestation_store.get_row(
        attestation_store.TABLE_DECISIONS,
        "decision_key",
        f"failure:{bad_case}:tick",
    )
    assert failure_row_after is not None and failure_row_after["status"] == "RESOLVED"

    ledger_before = _ledger_count()
    for cid in (c_bad_not, c_bad_acc, c_good, c_mixed):
        contracts.run_rules(contract_id=cid, actor_id="user:alice")
    # "!= ACCEPTED" is now false; "== ACCEPTED" pays once; already-executed
    # healthy rules do not pay again.
    bad_not_after = _rule_events(c_bad_not)
    assert bad_not_after[-1]["evaluated"] is True and bad_not_after[-1]["executed"] is False
    assert bad_not_after[-1]["reason"] == "condition false"
    assert bad_not_after[-1]["condition_evidence"]["reads"] == [
        {"ref": bad_ref, "value": "ACCEPTED"}
    ]
    bad_acc_after = _rule_events(c_bad_acc)
    assert bad_acc_after[-1]["executed"] is True
    assert bad_acc_after[-1]["condition_evidence"]["reads"] == [
        {"ref": bad_ref, "value": "ACCEPTED"}
    ]
    assert len(good_events) == len(_rule_events(c_good)) == 1
    mixed_after = _rule_events(c_mixed)
    # r_bad now evaluates false (one manual receipt); r_good is already
    # exhausted so the manual retrigger records the existing "schedule
    # blocked" receipt (legacy manual semantics) and pays nothing again.
    assert [(e["rule_id"], e["executed"], e["reason"]) for e in mixed_after[2:]] == [
        ("r_bad", False, "condition false"),
        ("r_good", False, "schedule blocked"),
    ]
    # Total: good contract 100, mixed r_good 10, bad accepted 100.
    assert (_cash(env, "user:alice"), _cash(env, "user:bob")) == (99_790.0, 100_210.0)
    assert _ledger_count() == ledger_before + 2  # bad_acc payment; no repeat of others

    # Repeat runs and restart: no duplicate payment.
    ledger_after = _ledger_count()
    for cid in (c_bad_not, c_bad_acc, c_good, c_mixed):
        contracts.run_rules(contract_id=cid, actor_id="user:alice")
    restarted_svc = env.service()
    restarted_svc.tick(now=T1_31)
    contracts.run_rules(contract_id=c_bad_acc, actor_id="user:alice")
    assert _ledger_count() == ledger_after
    assert (_cash(env, "user:alice"), _cash(env, "user:bob")) == (99_790.0, 100_210.0)


# ---------------------------------------------------------------------------
# 3. Review adapter failure: following bindings defer, pinned fixed keeps going
# ---------------------------------------------------------------------------


def _open_exception_and_issue(env, svc, *, key: str = "review-fail") -> tuple[str, str, str]:
    env.set_time(T1)
    request = base_request(
        mode="EXCEPTION",
        fee=0.0,
        challenge_window_seconds=600,
        guarantee_limit=1_000.0,
        challenge_policy=dict(CHALLENGE_POLICY),
    )
    case_id = open_case(svc, request=request, request_key=f"{key}-case", now=T1)
    material_id = _submit_material(svc, case_id, key=key, signals=["violation"])
    env.set_time(T1_30)
    report = svc.tick(now=T1_30)
    entries = [r for r in report["exception_reports"] if r.get("case_id") == case_id]
    assert len(entries) == 1, report
    claim_id = entries[0]["claim_id"]
    claim = svc.get_claim(CLIENT, claim_id, as_of=T1_30)
    assert claim["conclusion"] == "FOUND"
    return case_id, claim_id, material_id


def test_review_adapter_failure_defers_following_bindings_and_keeps_pinned_fixed(env):
    env.new_room()
    spy = SpyAdapter()
    svc = env.service(adapters={"offline:deterministic": spy})
    contracts = _service()
    env.fund(BOND, 10_000.0)
    case_id, claim_id, material_id = _open_exception_and_issue(env, svc, key="review-fail")
    _issue = dict(case_id=case_id, claim_id=claim_id, window_start=T1, window_end=T1_30)

    fixed_binding = _binding(
        _issue, pinned=True, accept_corrections=False, conclusions=["FOUND"]
    )
    follow_binding = _binding(
        _issue, pinned=True, accept_corrections=True, conclusions=["FOUND"]
    )
    fixed_ref = _ref(fixed_binding)
    follow_ref = _ref(follow_binding)

    c_pinned = _one_rule_contract(
        contracts,
        binding=fixed_binding,
        condition=_eq(fixed_ref, "ACCEPTED"),
        quantity=50.0,
        title="pinned fixed history",
    )
    c_follow_accepted = _one_rule_contract(
        contracts,
        binding=follow_binding,
        condition=_eq(follow_ref, "ACCEPTED"),
        quantity=100.0,
        title="following accepted",
    )
    c_follow_not = _one_rule_contract(
        contracts,
        binding=follow_binding,
        condition=_ne(follow_ref, "ACCEPTED"),
        quantity=200.0,
        title="following not accepted",
    )

    # Challenge filed with replacement evidence that would overturn FOUND to
    # NOT_FOUND.  The next review attempt fails at the adapter boundary.
    env.set_time(T1_35)
    filed = svc.submit_challenge(
        case_id=case_id,
        challenger_id=SUBJECT,
        claim_id=claim_id,
        grounds="replacement invoice shows ordinary customer support",
        materials=[
            {
                "title": "replacement invoice",
                "text": "ordinary customer support invoice",
                "content": {"signals": ["compliant"]},
            }
        ],
        request_key="review-fail-challenge",
        now=T1_35,
    )
    challenge_id = filed["challenge_id"]
    assert filed["status"] == "OPEN" and filed["deposit_paid"] is True
    escrow = svc.get_case(CLIENT, case_id, as_of=T1_35)["escrow_account"]
    assert env.cash(escrow) == 300.0

    spy.fail_first = spy.failures + 1  # the next adapter call (the review) fails
    env.set_time(T1_36)
    failed_review = svc.tick(now=T1_36)
    # No ruling, no correction, no money moved by the failed review.
    pending = svc.get_challenge(CLIENT, challenge_id)
    assert pending["status"] == "UNDER_REVIEW" and pending["final"] is False
    assert pending["ruling"] is None
    assert env.cash(escrow) == 300.0 and env.cash(BOND) == 10_000.0
    assert svc.adapter_call_count(case_id=case_id) == 2

    # Manual runs during the failed review:
    # * pinned fixed history evaluates the issued FOUND version and pays once;
    # * following bindings defer (the correction result is unknown this cycle).
    for cid in (c_pinned, c_follow_accepted, c_follow_not):
        contracts.run_rules(contract_id=cid, actor_id="user:alice")
    pinned_events = _rule_events(c_pinned)
    # Only the pinned contract may pay (50); following contracts must defer
    # rather than pay on the stale FOUND version or fabricated non-acceptance.
    assert (_cash(env, "user:alice"), _cash(env, "user:bob")) == (99_950.0, 100_050.0)
    assert pinned_events[-1]["executed"] is True
    assert pinned_events[-1]["condition_evidence"]["reads"] == [
        {"ref": fixed_ref, "value": "ACCEPTED"}
    ]
    assert _deferred(_rule_events(c_follow_accepted))
    assert _deferred(_rule_events(c_follow_not))
    assert _rule_events(c_follow_accepted)[-1]["executed"] is False
    assert _rule_events(c_follow_not)[-1]["executed"] is False
    assert env.cash(escrow) == 300.0 and env.cash(BOND) == 10_000.0
    assert failed_review["errors"] == []
    assert failed_review["challenges_reviewed"] == []
    assert failed_review.get("pending_failures"), failed_review

    # Retry: the review now runs, overturns to NOT_FOUND and settles once.
    env.set_time(T1_37)
    retried = svc.tick(now=T1_37)
    assert retried["errors"] == [] and retried.get("pending_failures") == []
    assert [item["challenge_id"] for item in retried["challenges_reviewed"]] == [
        challenge_id
    ]
    done = svc.get_challenge(CLIENT, challenge_id)
    assert done["status"] == "OVERTURNED" and done["final"] is True
    new_claim_id = done["ruling_detail"]["new_claim_id"]
    assert new_claim_id and new_claim_id != claim_id
    assert svc.get_claim(CLIENT, new_claim_id, as_of=T1_37)["conclusion"] == "NOT_FOUND"
    assert svc.adapter_call_count(case_id=case_id) == 3

    ledger_before_payout = _ledger_count()
    for cid in (c_pinned, c_follow_accepted, c_follow_not):
        contracts.run_rules(contract_id=cid, actor_id="user:alice")
    # Pinned fixed version already paid: no repeat.  Following ACCEPTED now
    # evaluates NOT_ACCEPTED (no pay); following NOT_ACCEPTED pays once.
    assert len(_rule_events(c_pinned)) == 1
    follow_acc_events = _rule_events(c_follow_accepted)
    assert [e["executed"] for e in follow_acc_events] == [False, False]
    assert follow_acc_events[-1]["condition_evidence"]["reads"] == [
        {"ref": follow_ref, "value": "NOT_ACCEPTED"}
    ]
    follow_not_events = _rule_events(c_follow_not)
    assert [e["executed"] for e in follow_not_events] == [False, True]
    assert follow_not_events[-1]["condition_evidence"]["reads"] == [
        {"ref": follow_ref, "value": "NOT_ACCEPTED"}
    ]
    assert (_cash(env, "user:alice"), _cash(env, "user:bob")) == (99_750.0, 100_250.0)
    # Review settlement happened exactly once (deposit refund, service review
    # fee, guarantee payout).
    payments = svc.list_payments(observer_id=CLIENT, case_id=case_id)
    keys = [row["payment_key"] for row in payments]
    assert len(keys) == len(set(keys))
    assert set(keys) == {
        f"challenge:{challenge_id}:deposit",
        f"challenge:{challenge_id}:deposit_refund",
        f"challenge:{challenge_id}:review_fee_service",
        f"challenge:{challenge_id}:guarantee_payout",
    }
    assert done["deposit_status"] == "REFUNDED"
    assert env.cash(BOND) == 10_000.0 - 260.0
    assert env.cash(escrow) == 0.0

    # Repeat ticks / manual runs / restart: nothing double-paid or re-settled.
    ledger_after = _ledger_count()
    for cid in (c_pinned, c_follow_accepted, c_follow_not):
        contracts.run_rules(contract_id=cid, actor_id="user:alice")
    svc.tick(now=T1_37)
    close_connection(env.rooms[-1])
    restarted = env.service(adapters={"offline:deterministic": SpyAdapter()})
    env.set_time(T1_37)
    restarted.tick(now=T1_37)
    contracts.run_rules(contract_id=c_follow_not, actor_id="user:alice")
    contracts.run_rules(contract_id=c_follow_accepted, actor_id="user:alice")
    assert _ledger_count() == ledger_after
    assert (_cash(env, "user:alice"), _cash(env, "user:bob")) == (99_750.0, 100_250.0)
    assert env.cash(BOND) == 10_000.0 - 260.0
    assert env.cash(escrow) == 0.0
    # No working-paper material or secret leaked into rule events/explanations.
    for cid in (c_pinned, c_follow_accepted, c_follow_not):
        blob = json.dumps(_rule_events(cid), ensure_ascii=False)
        assert material_id not in blob
        assert "SECRET-WORKING-PAPER" not in blob
        assert case_id not in blob and claim_id not in blob and new_claim_id not in blob


# ---------------------------------------------------------------------------
# 4. Old issued period + pinned/following history survive a later period failure
# ---------------------------------------------------------------------------


def test_periodic_old_period_and_pinned_history_are_not_blocked_by_later_failure(env):
    env.new_room()
    spy = SpyAdapter()
    svc = env.service(adapters={"offline:deterministic": spy})
    contracts = _service()
    env.set_time(T1)
    case_id = _periodic_case(
        env, svc, key="old-period", obs_start=T1, obs_end=T2, interval=1800, miss_after=600
    )
    _submit_material(svc, case_id, key="old-period", signals=["violation"])

    # p0 (10:00-10:30) succeeds normally and is fixed.
    env.set_time(T1_30)
    first = svc.tick(now=T1_30)
    assert first["errors"] == [] and first.get("pending_failures") == []
    assert [r["period_index"] for r in first["reports_issued"]] == [0]
    p0_claim_id = svc.list_claims(CLIENT, case_id, as_of=T1_30)[0]["claim_id"]

    p0_pinned = _periodic_binding(
        case_id,
        period_index=0,
        claim_id=p0_claim_id,
        accept_corrections=False,
        conclusions=["FOUND"],
    )
    p0_follow = _periodic_binding(
        case_id,
        period_index=0,
        claim_id=p0_claim_id,
        accept_corrections=True,
        conclusions=["FOUND"],
    )
    p0_root_window = _periodic_binding(
        case_id,
        period_index=None,
        window_start=T1,
        window_end=T1_30,
        accept_corrections=False,
        conclusions=["FOUND"],
    )
    p1_binding = _periodic_binding(
        case_id,
        period_index=1,
        window_start=T1_30,
        window_end=T2,
        accept_corrections=False,
        conclusions=["FOUND"],
    )
    c_pinned = _one_rule_contract(
        contracts,
        binding=p0_pinned,
        condition=_eq(_ref(p0_pinned), "ACCEPTED"),
        quantity=30.0,
        title="pinned p0",
    )
    c_follow = _one_rule_contract(
        contracts,
        binding=p0_follow,
        condition=_eq(_ref(p0_follow), "ACCEPTED"),
        quantity=40.0,
        title="following p0",
    )
    c_root = _one_rule_contract(
        contracts,
        binding=p0_root_window,
        condition=_eq(_ref(p0_root_window), "ACCEPTED"),
        quantity=50.0,
        title="root p0 window",
    )
    c_p1_acc = _one_rule_contract(
        contracts,
        binding=p1_binding,
        condition=_eq(_ref(p1_binding), "ACCEPTED"),
        quantity=60.0,
        title="p1 accepted",
    )
    c_p1_not = _one_rule_contract(
        contracts,
        binding=p1_binding,
        condition=_ne(_ref(p1_binding), "ACCEPTED"),
        quantity=70.0,
        title="p1 not accepted",
    )

    # p1 (10:30-11:00) adapter attempt fails at 11:00, before its miss deadline
    # (11:10): the failure is local to p1.
    spy.fail_first = spy.failures + 1
    env.set_time(T2)
    failed = svc.tick(now=T2)
    assert failed["errors"] == []
    assert failed.get("pending_failures"), failed
    assert failed["reports_issued"] == [] and failed["missing_reports"] == []

    for cid in (c_pinned, c_follow, c_root, c_p1_acc, c_p1_not):
        contracts.run_rules(contract_id=cid, actor_id="user:alice")
    # p0 pinned/following/root results are already fixed and unaffected by the
    # later period failure: 30 + 40 + 50 = 120 paid.
    assert (_cash(env, "user:alice"), _cash(env, "user:bob")) == (99_880.0, 100_120.0)
    for cid, ref in (
        (c_pinned, _ref(p0_pinned)),
        (c_follow, _ref(p0_follow)),
        (c_root, _ref(p0_root_window)),
    ):
        events = _rule_events(cid)
        assert events[-1]["executed"] is True
        assert events[-1]["condition_evidence"]["reads"] == [{"ref": ref, "value": "ACCEPTED"}]
    # p1 bindings defer (no fabricated NOT_FOUND payment).
    for cid in (c_p1_acc, c_p1_not):
        events = _rule_events(cid)
        assert _deferred(events) and events[-1]["executed"] is False

    # Retry succeeds at 11:01: p1 FOUND is issued and only the "== ACCEPTED"
    # contract pays (60); the "!= ACCEPTED" contract evaluates false.
    env.set_time(T2_1)
    retried = svc.tick(now=T2_1)
    assert retried["errors"] == [] and retried.get("pending_failures") == []
    assert [r["period_index"] for r in retried["reports_issued"]] == [1]
    p1_claim = svc.list_claims(CLIENT, case_id, as_of=T2_1)[-1]
    assert p1_claim["period_index"] == 1 and p1_claim["conclusion"] == "FOUND"

    ledger_before = _ledger_count()
    for cid in (c_pinned, c_follow, c_root, c_p1_acc, c_p1_not):
        contracts.run_rules(contract_id=cid, actor_id="user:alice")
    assert _rule_events(c_p1_acc)[-1]["executed"] is True
    p1_not_after = _rule_events(c_p1_not)
    assert p1_not_after[-1]["executed"] is False
    assert p1_not_after[-1]["reason"] == "condition false"
    assert p1_not_after[-1]["condition_evidence"]["reads"] == [
        {"ref": _ref(p1_binding), "value": "ACCEPTED"}
    ]
    assert (_cash(env, "user:alice"), _cash(env, "user:bob")) == (99_820.0, 100_180.0)
    assert _ledger_count() == ledger_before + 2  # only c_p1_acc paid

    # Repeats/restart: no duplicate payment or statement.
    for _ in range(2):
        svc.tick(now=T2_1)
        for cid in (c_pinned, c_follow, c_root, c_p1_acc, c_p1_not):
            contracts.run_rules(contract_id=cid, actor_id="user:alice")
    restarted = env.service(adapters={"offline:deterministic": SpyAdapter()})
    restarted.tick(now=T2_1)
    contracts.run_rules(contract_id=c_p1_acc, actor_id="user:alice")
    assert _ledger_count() == ledger_before + 2
    assert (_cash(env, "user:alice"), _cash(env, "user:bob")) == (99_820.0, 100_180.0)


# ---------------------------------------------------------------------------
# 5. Adapter failure converting to MISSING_REPORT/NO_REPORT is legitimate
# ---------------------------------------------------------------------------


def test_adapter_failure_then_missing_report_becomes_legitimate_and_pays_once(env):
    env.new_room()
    spy = SpyAdapter(fail_first=2)  # keep failing through the miss deadline
    svc = env.service(adapters={"offline:deterministic": spy})
    contracts = _service()
    env.set_time(T1)
    case_id = _periodic_case(env, svc, key="miss-report", miss_after=600)
    _submit_material(svc, case_id, key="miss-report", signals=["violation"])
    binding = _periodic_binding(case_id, period_index=0, window_start=T1, window_end=T1_30)
    ref = _ref(binding)
    # "!= ACCEPTED" would wrong-pay on the failed attempt's NOT_FOUND; after
    # the procedural NO_REPORT record it is a legitimate NOT_ACCEPTED result.
    c_not = _one_rule_contract(
        contracts,
        binding=binding,
        condition=_ne(ref, "ACCEPTED"),
        quantity=100.0,
        title="pays on not accepted / no report",
    )

    env.set_time(T1_30)
    first = svc.tick(now=T1_30)
    assert first["errors"] == [] and first["missing_reports"] == []
    assert first.get("pending_failures")
    contracts.run_rules(contract_id=c_not, actor_id="user:alice")
    assert _deferred(_rule_events(c_not))
    assert (_cash(env, "user:alice"), _cash(env, "user:bob")) == (100_000.0, 100_000.0)
    assert _ledger_count() == 0

    # 10:40 = miss deadline (p_end + grace + miss_after).  The second adapter
    # failure now records a procedural MISSING_REPORT / NO_REPORT claim.
    env.set_time(T1_40)
    second = svc.tick(now=T1_40)
    assert second["errors"] == [] and second.get("pending_failures") == []
    assert [m["period_index"] for m in second["missing_reports"]] == [0]
    claims = svc.list_claims(CLIENT, case_id, as_of=T1_40)
    assert len(claims) == 1
    claim = claims[0]
    assert claim["statement_kind"] == "MISSING_REPORT"
    assert claim["conclusion"] == "NO_REPORT"
    assert claim["investigated"] is False
    assert svc.adapter_call_count(case_id=case_id) == 2
    assert _claim_count() == 1

    # The real NO_REPORT claim is a legitimate outcome (not a system failure):
    # the condition now evaluates NOT_ACCEPTED and pays exactly once.
    contracts.run_rules(contract_id=c_not, actor_id="user:alice")
    events = _rule_events(c_not)
    assert [e["executed"] for e in events] == [False, True]
    assert events[-1]["condition_evidence"]["reads"] == [{"ref": ref, "value": "NOT_ACCEPTED"}]
    assert (_cash(env, "user:alice"), _cash(env, "user:bob")) == (99_900.0, 100_100.0)
    assert _ledger_count() == 2

    # Repeating tick / manual run / restart never duplicates the payment.
    ledger_after = _ledger_count()
    svc.tick(now=T1_40)
    contracts.run_rules(contract_id=c_not, actor_id="user:alice")
    restarted = env.service(adapters={"offline:deterministic": SpyAdapter(fail_first=99)})
    restarted.tick(now=T1_40)
    contracts.run_rules(contract_id=c_not, actor_id="user:alice")
    assert _ledger_count() == ledger_after
    assert (_cash(env, "user:alice"), _cash(env, "user:bob")) == (99_900.0, 100_100.0)
    assert "SECRET-WORKING-PAPER" not in json.dumps(second, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 6. Whole-tick exception marker: manual run_rules parity and clean recovery
# ---------------------------------------------------------------------------


def test_top_level_tick_failure_marks_cycle_and_defers_manual_rules_until_recovery(
    env, monkeypatch
):
    env.new_room()
    svc = env.service()
    contracts = _service()
    env.set_time(T1)
    case_id = _periodic_case(env, svc, key="cycle-real", miss_after=600)
    _submit_material(svc, case_id, key="cycle-real", signals=["violation"])
    binding = _periodic_binding(case_id, period_index=0, window_start=T1, window_end=T1_30)
    ref = _ref(binding)
    c_att = _one_rule_contract(
        contracts,
        binding=binding,
        condition=_ne(ref, "ACCEPTED"),
        quantity=100.0,
        title="would pay on not accepted",
    )
    c_plain = _plain_rule_contract(contracts, quantity=10.0)

    # Fail the first top-level open-case scan inside tick().  The exception
    # propagates to the caller but the cycle marker is persisted best-effort.
    original_list_rows = attestation_store.list_rows
    state = {"fail": True}

    def flaky_list_rows(table, **kwargs):
        if (
            state["fail"]
            and table == attestation_store.TABLE_CASES
            and str(kwargs.get("where") or "").startswith("status NOT IN")
        ):
            state["fail"] = False
            raise RuntimeError("simulated whole-tick store failure")
        return original_list_rows(table, **kwargs)

    monkeypatch.setattr(attestation_store, "list_rows", flaky_list_rows)
    env.set_time(T1_30)
    with pytest.raises(RuntimeError, match="simulated whole-tick store failure"):
        svc.tick(now=T1_30)
    assert _claim_count() == 0
    assert _ledger_count() == 0
    cycle_row = attestation_store.get_row(
        attestation_store.TABLE_DECISIONS, "decision_key", "failure:cycle"
    )
    assert cycle_row is not None and cycle_row["status"] == "FAILED"
    assert cycle_row["case_id"] == "*" and cycle_row["decision_type"] == "CYCLE"

    # Manual run while the whole-cycle marker is active: attestation rule
    # defers (no wrong payment); the unrelated plain contract still executes.
    contracts.run_rules(contract_id=c_att, actor_id="user:alice")
    contracts.run_rules(contract_id=c_plain, actor_id="user:alice")
    assert (_cash(env, "user:alice"), _cash(env, "user:bob")) == (99_990.0, 100_010.0)
    att_events = _rule_events(c_att)
    assert len(att_events) == 1
    assert _deferred(att_events)
    assert att_events[0]["condition_evidence"]["defer_reason"] == "attestation_cycle_failed"
    assert att_events[0]["condition_evidence"]["pending_refs"] == [
        {"ref": ref, "reason": "attestation_cycle_failed"}
    ]
    plain_events = _rule_events(c_plain)
    assert [e["executed"] for e in plain_events] == [True]
    assert _ledger_count() == 2  # only the plain 10 payment
    safe_text = json.dumps([att_events, plain_events, cycle_row], ensure_ascii=False)
    assert case_id not in safe_text and "SECRET-WORKING-PAPER" not in safe_text

    # Next tick completes: the real FOUND statement is issued, the cycle marker
    # is RESOLVED, and the contract evaluates normally (NOT_ACCEPTED condition
    # is false against ACCEPTED); nothing was paid on failure.
    env.set_time(T1_31)
    recovered = svc.tick(now=T1_31)
    assert recovered["errors"] == [] and recovered.get("pending_failures") == []
    assert [r["case_id"] for r in recovered["reports_issued"]] == [case_id]
    cycle_row2 = attestation_store.get_row(
        attestation_store.TABLE_DECISIONS, "decision_key", "failure:cycle"
    )
    assert cycle_row2 is not None and cycle_row2["status"] == "RESOLVED"
    contracts.run_rules(contract_id=c_att, actor_id="user:alice")
    att_after = _rule_events(c_att)
    assert [e["executed"] for e in att_after] == [False, False]
    assert att_after[-1]["evaluated"] is True and att_after[-1]["reason"] == "condition false"
    assert att_after[-1]["condition_evidence"]["reads"] == [{"ref": ref, "value": "ACCEPTED"}]
    assert (_cash(env, "user:alice"), _cash(env, "user:bob")) == (99_990.0, 100_010.0)

    # Repeat tick/manual/restart: no duplicate payment.
    before = _ledger_count()
    for _ in range(2):
        svc.tick(now=T1_31)
        contracts.run_rules(contract_id=c_att, actor_id="user:alice")
        contracts.run_rules(contract_id=c_plain, actor_id="user:alice")
    assert _ledger_count() == before
