"""P0.3: scheduler and normal-outcome certification failure tests.

Companion to ``test_certification_failure_contracts.py`` (which covers local
tick/adapter/review/cycle failures via direct real services).  These tests
drive the production ``ContractRuleScheduler`` loop with real services and
verify that normal certification states (not yet due, NOT_FOUND,
INSUFFICIENT_MATERIAL, DEFAULT_PASS, MISSING_REPORT) are never mistaken for
system failures.

All tests use isolated real SQLite rooms and the real offline deterministic
adapter (or a failure-injecting spy at the adapter boundary).  No default room
database, network or online model is touched.
"""

from __future__ import annotations

import asyncio

import pytest

from attestation_fixture import (  # noqa: F401
    SpyAdapter,
    T1,
    T1_30,
    T2,
    T2_5,
    base_request,
    env,
    open_case,
)

from certification_failure_support import (
    CLIENT,
    T1_20,
    _cash,
    _deferred,
    _one_rule_contract,
    _periodic_binding,
    _periodic_case,
    _plain_rule_contract,
    _submit_material,
    _wait_until,
)

from attestation_contract_reference_support import (
    _eq,
    _ledger_count,
    _ne,
    _ref,
    _rule_events,
    _service,
)

from ifrontier.infra.sqlite import attestations as attestation_store
from ifrontier.services.rule_scheduler import ContractRuleScheduler


@pytest.fixture(autouse=True)
def _isolate_p0_3_environment(tmp_path, monkeypatch):
    """Explicitly isolate room data/global studio DB for these real-service tests."""

    monkeypatch.setenv("IF_ROOM_DATA_ROOT", str(tmp_path / "rooms"))
    monkeypatch.setenv("IF_GLOBAL_STUDIO_DB", str(tmp_path / "global_studio.db"))
    yield


# ---------------------------------------------------------------------------
# 7. Scheduler: local adapter failure keeps the batch running, defers exactly
# ---------------------------------------------------------------------------


def test_scheduler_local_failure_defers_only_dependent_rules_and_recovers(env):
    env.new_room()
    spy = SpyAdapter(fail_first=1)
    svc = env.service(adapters={"offline:deterministic": spy})
    contracts = _service()
    env.set_time(T1)
    case_id = _periodic_case(env, svc, key="sched-local", miss_after=600)
    _submit_material(svc, case_id, key="sched-local", signals=["violation"])
    binding = _periodic_binding(case_id, period_index=0, window_start=T1, window_end=T1_30)
    ref = _ref(binding)
    c_att = _one_rule_contract(
        contracts,
        binding=binding,
        condition=_eq(ref, "ACCEPTED"),
        quantity=100.0,
        title="attestation dependent",
    )
    c_plain = _plain_rule_contract(contracts, quantity=10.0)

    scheduler = ContractRuleScheduler(
        contract_service=contracts,
        attestation_service=svc,
        tick_interval_seconds=0.5,
        batch_size=10,
        bypass_human_gate=True,
    )
    env.set_time(T1_30)

    async def scenario() -> None:
        scheduler.start()
        try:
            await _wait_until(
                lambda: scheduler.last_tick_stats.get("deferred") == 1
                and _cash(env, "user:bob") == 100_010.0
            )
        finally:
            await scheduler.stop()

        att_stats = dict(scheduler.last_attestation_stats)
        tick_stats = dict(scheduler.last_tick_stats)
        # Clean = False (local adapter failure) but the cycle itself did not
        # crash, so the batch ran; only the affected rule deferred.
        assert att_stats["ok"] is False
        assert att_stats["cycle_failed"] is False
        assert att_stats["errors"] == 0 and att_stats["pending_failures"] == 1
        assert att_stats["failures"] and att_stats["failures"][0]["case_id"] == case_id
        assert att_stats["failures"][0]["stage"] == "report"
        assert tick_stats["candidates"] == 2
        assert tick_stats["completed"] == 2 and tick_stats["failed"] == 0
        assert tick_stats["deferred"] == 1
        assert tick_stats["deferred_rules"] == [
            {
                "contract_id": c_att,
                "rule_id": "r1",
                "refs": [ref],
                "reason": "report",
            }
        ]
        assert "skipped_contracts" not in tick_stats
        # Unrelated contract paid quickly; the dependent contract has no
        # per-tick scheduler receipt and no payment.
        assert [e["executed"] for e in _rule_events(c_plain)] == [True]
        assert _rule_events(c_att) == []
        assert (_cash(env, "user:alice"), _cash(env, "user:bob")) == (99_990.0, 100_010.0)
        assert _ledger_count() == 2

        # Manual trigger during the pending window matches the scheduler's
        # economic outcome: deferred receipt, no payment.
        contracts.run_rules(contract_id=c_att, actor_id="user:alice")
        manual_events = _rule_events(c_att)
        assert len(manual_events) == 1 and _deferred(manual_events)
        assert manual_events[0]["condition_evidence"]["defer_reason"] == (
            "attestation_computation_pending"
        )
        assert (_cash(env, "user:alice"), _cash(env, "user:bob")) == (99_990.0, 100_010.0)

        # Restart the scheduler at the same instant: the retry succeeds, the
        # FOUND statement is issued and the dependent contract pays once.
        scheduler.start()
        try:
            await _wait_until(
                lambda: _cash(env, "user:bob") == 100_110.0
                and any(e.get("executed") is True for e in _rule_events(c_att))
            )
        finally:
            await scheduler.stop()
        recovered_stats = dict(scheduler.last_attestation_stats)
        assert recovered_stats["ok"] is True and recovered_stats["cycle_failed"] is False
        assert recovered_stats["pending_failures"] == 0 and recovered_stats["errors"] == 0
        events = _rule_events(c_att)
        assert [e["executed"] for e in events] == [False, True]
        assert events[-1]["condition_evidence"]["reads"] == [{"ref": ref, "value": "ACCEPTED"}]
        assert (_cash(env, "user:alice"), _cash(env, "user:bob")) == (99_890.0, 100_110.0)
        assert _ledger_count() == 4

        # Manual retrigger after settlement: no duplicate payment or event.
        contracts.run_rules(contract_id=c_att, actor_id="user:alice")
        assert len(_rule_events(c_att)) == 2
        assert _ledger_count() == 4

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 8. Scheduler: whole-cycle failure skips only attestation-dependent contracts
# ---------------------------------------------------------------------------


def test_scheduler_cycle_failure_skips_attestation_contracts_unrelated_continue(
    env, monkeypatch
):
    env.new_room()
    svc = env.service()
    contracts = _service()
    env.set_time(T1)
    case_id = _periodic_case(env, svc, key="sched-cycle", miss_after=600)
    _submit_material(svc, case_id, key="sched-cycle", signals=["violation"])
    binding = _periodic_binding(case_id, period_index=0, window_start=T1, window_end=T1_30)
    ref = _ref(binding)
    c_att_acc = _one_rule_contract(
        contracts,
        binding=binding,
        condition=_eq(ref, "ACCEPTED"),
        quantity=100.0,
        title="attestation accepted",
    )
    c_att_not = _one_rule_contract(
        contracts,
        binding=binding,
        condition=_ne(ref, "ACCEPTED"),
        quantity=70.0,
        title="attestation not accepted",
    )
    c_plain = _plain_rule_contract(contracts, quantity=10.0)

    original_tick = svc.tick
    calls = {"n": 0}

    def flaky_tick(*, now=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated whole-cycle tick failure")
        return original_tick(now=now)

    monkeypatch.setattr(svc, "tick", flaky_tick)
    scheduler = ContractRuleScheduler(
        contract_service=contracts,
        attestation_service=svc,
        tick_interval_seconds=0.5,
        batch_size=10,
        bypass_human_gate=True,
    )
    env.set_time(T1_30)

    async def scenario() -> None:
        scheduler.start()
        try:
            await _wait_until(
                lambda: scheduler.last_tick_stats.get("skipped_contracts") is True
                and _cash(env, "user:bob") == 100_010.0
            )
        finally:
            await scheduler.stop()
        att_stats = dict(scheduler.last_attestation_stats)
        tick_stats = dict(scheduler.last_tick_stats)
        assert att_stats["ok"] is False
        assert att_stats["cycle_failed"] is True
        assert "simulated whole-cycle tick failure" in att_stats["error"]
        assert tick_stats["skipped_contracts"] is True
        assert tick_stats["skipped_attestation_dependent"] == 2
        assert set(tick_stats["skipped_contract_ids"]) == {c_att_acc, c_att_not}
        assert tick_stats["candidates"] == 1
        assert tick_stats["completed"] == 1 and tick_stats["failed"] == 0
        # The plain contract continued and paid once; attestation contracts got
        # no per-tick receipts and no payment.
        assert [e["executed"] for e in _rule_events(c_plain)] == [True]
        assert _rule_events(c_att_acc) == [] and _rule_events(c_att_not) == []
        assert (_cash(env, "user:alice"), _cash(env, "user:bob")) == (99_990.0, 100_010.0)
        assert _ledger_count() == 2
        cycle_row = attestation_store.get_row(
            attestation_store.TABLE_DECISIONS, "decision_key", "failure:cycle"
        )
        assert cycle_row is not None and cycle_row["status"] == "FAILED"
        assert cycle_row["case_id"] == "*"

        # Manual run while the cycle marker is active: both attestation
        # contracts defer (no wrong payment on the "!= ACCEPTED" contract).
        contracts.run_rules(contract_id=c_att_acc, actor_id="user:alice")
        contracts.run_rules(contract_id=c_att_not, actor_id="user:alice")
        for cid in (c_att_acc, c_att_not):
            events = _rule_events(cid)
            assert len(events) == 1 and _deferred(events)
            assert events[0]["condition_evidence"]["defer_reason"] == "attestation_cycle_failed"
            assert events[0]["condition_evidence"]["pending_refs"] == [
                {"ref": ref, "reason": "attestation_cycle_failed"}
            ]
        assert (_cash(env, "user:alice"), _cash(env, "user:bob")) == (99_990.0, 100_010.0)
        assert _ledger_count() == 2

        # Restart scheduler: tick succeeds, the real FOUND claim is issued, the
        # cycle marker resolves, c_att_acc pays once and c_att_not is false.
        scheduler.start()
        try:
            await _wait_until(
                lambda: _cash(env, "user:bob") == 100_110.0
                and any(e.get("executed") is True for e in _rule_events(c_att_acc))
            )
        finally:
            await scheduler.stop()
        cycle_row2 = attestation_store.get_row(
            attestation_store.TABLE_DECISIONS, "decision_key", "failure:cycle"
        )
        assert cycle_row2 is not None and cycle_row2["status"] == "RESOLVED"
        assert [e["executed"] for e in _rule_events(c_att_acc)] == [False, True]
        # Scheduler system:tick writes no per-tick receipt for a false condition,
        # so c_att_not still has only the manual deferral receipt and never paid.
        att_not_before_manual = _rule_events(c_att_not)
        assert len(att_not_before_manual) == 1
        assert _deferred(att_not_before_manual)
        assert att_not_before_manual[0]["executed"] is False
        assert (_cash(env, "user:alice"), _cash(env, "user:bob")) == (99_890.0, 100_110.0)
        assert _ledger_count() == 4

        # Manual runs after recovery: c_att_acc is SETTLED (no-op); c_att_not
        # now evaluates the real ACCEPTED statement as false (manual receipt)
        # and never pays.
        contracts.run_rules(contract_id=c_att_acc, actor_id="user:alice")
        contracts.run_rules(contract_id=c_att_not, actor_id="user:alice")
        att_not_events = _rule_events(c_att_not)
        assert [e["executed"] for e in att_not_events] == [False, False]
        assert att_not_events[-1]["reason"] == "condition false"
        assert att_not_events[-1]["condition_evidence"]["reads"] == [
            {"ref": ref, "value": "ACCEPTED"}
        ]
        assert _ledger_count() == 4
        assert (_cash(env, "user:alice"), _cash(env, "user:bob")) == (99_890.0, 100_110.0)
        assert att_not_events[-1]["executed"] is False

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 9. Normal certification states are never mistaken for system failures
# ---------------------------------------------------------------------------


def test_not_due_not_found_and_insufficient_material_are_normal_not_failures(env):
    env.new_room()
    svc = env.service()
    contracts = _service()
    env.set_time(T1)

    # (a) Not yet due: no failure marker exists; normal NOT_FOUND semantics
    # apply (only system exceptions defer; a rule choosing "!= ACCEPTED" pays
    # under the pre-existing not-yet-issued semantics).
    not_due_case = _periodic_case(env, svc, key="normal-not-due", miss_after=600)
    not_due_binding = _periodic_binding(
        not_due_case, period_index=0, window_start=T1, window_end=T1_30
    )
    not_due_ref = _ref(not_due_binding)
    c_not_due_acc = _one_rule_contract(
        contracts,
        binding=not_due_binding,
        condition=_eq(not_due_ref, "ACCEPTED"),
        quantity=20.0,
        title="not due accepted",
    )
    c_not_due_not = _one_rule_contract(
        contracts,
        binding=not_due_binding,
        condition=_ne(not_due_ref, "ACCEPTED"),
        quantity=30.0,
        title="not due not accepted",
    )

    # (b) Normal negative result: a real reviewed NOT_FOUND statement.
    normal_case = _periodic_case(env, svc, key="normal-not-found", miss_after=600)
    _submit_material(svc, normal_case, key="normal-not-found", signals=["compliant"])
    normal_binding = _periodic_binding(
        normal_case, period_index=0, window_start=T1, window_end=T1_30
    )
    c_normal = _one_rule_contract(
        contracts,
        binding=normal_binding,
        condition=_eq(_ref(normal_binding), "NOT_ACCEPTED"),
        quantity=40.0,
        title="normal NOT_FOUND -> NOT_ACCEPTED",
    )

    # (c) Insufficient material: an explicit INSUFFICIENT_MATERIAL conclusion.
    insuff_case = _periodic_case(
        env, svc, key="normal-insufficient", miss_after=600
    )
    insuff_binding = _periodic_binding(
        insuff_case, period_index=0, window_start=T1, window_end=T1_30
    )
    c_insuff = _one_rule_contract(
        contracts,
        binding=insuff_binding,
        condition=_eq(_ref(insuff_binding), "NOT_ACCEPTED"),
        quantity=50.0,
        title="INSUFFICIENT_MATERIAL -> NOT_ACCEPTED",
    )

    # Before period 0 ends (10:20): no statement and no failure row.
    env.set_time(T1_20)
    assert (
        attestation_store.list_rows(
            attestation_store.TABLE_DECISIONS,
            where="case_id = ? AND status IN ('FAILED', 'PENDING')",
            params=(not_due_case,),
        )
        == []
    )
    contracts.run_rules(contract_id=c_not_due_acc, actor_id="user:alice")
    contracts.run_rules(contract_id=c_not_due_not, actor_id="user:alice")
    not_due_acc_events = _rule_events(c_not_due_acc)
    not_due_not_events = _rule_events(c_not_due_not)
    assert not_due_acc_events[-1]["evaluated"] is True
    assert not_due_acc_events[-1]["executed"] is False
    assert not_due_acc_events[-1]["condition_evidence"]["reads"] == [
        {"ref": not_due_ref, "value": "NOT_FOUND"}
    ]
    assert not_due_not_events[-1]["evaluated"] is True
    assert not_due_not_events[-1]["executed"] is True
    assert _deferred(not_due_acc_events) == [] and _deferred(not_due_not_events) == []
    assert (_cash(env, "user:alice"), _cash(env, "user:bob")) == (99_970.0, 100_030.0)

    # At 10:30 the three statements are issued with their real conclusions.
    env.set_time(T1_30)
    report = svc.tick(now=T1_30)
    assert report["errors"] == [] and report.get("pending_failures") == []
    assert report["missing_reports"] == [] and report["incomplete_records"] == []
    by_case = {r["case_id"]: r for r in report["reports_issued"]}
    assert set(by_case) == {not_due_case, normal_case, insuff_case}
    assert svc.get_claim(CLIENT, by_case[normal_case]["claim_id"], as_of=T1_30)["conclusion"] == "NOT_FOUND"
    assert svc.get_claim(CLIENT, by_case[insuff_case]["claim_id"], as_of=T1_30)["conclusion"] == "INSUFFICIENT_MATERIAL"
    assert svc.adapter_call_count() == 3

    contracts.run_rules(contract_id=c_normal, actor_id="user:alice")
    contracts.run_rules(contract_id=c_insuff, actor_id="user:alice")
    # The not-due contracts are re-evaluated manually against the now-issued
    # NOT_FOUND statement: c_not_due_acc is a real (non-deferred) false result;
    # c_not_due_not is already SETTLED (once) so run_rules is a no-op.
    contracts.run_rules(contract_id=c_not_due_acc, actor_id="user:alice")
    contracts.run_rules(contract_id=c_not_due_not, actor_id="user:alice")
    for cid in (c_normal, c_insuff):
        events = _rule_events(cid)
        assert len(events) == 1
        assert events[0]["evaluated"] is True and events[0]["executed"] is True
        assert _deferred(events) == []
        assert events[0]["condition_evidence"]["reads"] == [
            {"ref": _ref(normal_binding if cid == c_normal else insuff_binding), "value": "NOT_ACCEPTED"}
        ]
    assert _rule_events(c_not_due_acc)[-1]["evaluated"] is True
    assert _rule_events(c_not_due_acc)[-1]["executed"] is False
    assert _rule_events(c_not_due_acc)[-1]["condition_evidence"]["reads"] == [
        {"ref": not_due_ref, "value": "NOT_ACCEPTED"}
    ]
    assert len(_rule_events(c_not_due_not)) == 1
    # Total: not-due "!=" 30 + normal NOT_FOUND 40 + insufficient 50 = 120.
    assert (_cash(env, "user:alice"), _cash(env, "user:bob")) == (99_880.0, 100_120.0)

    # No case has any active failure marker; only READY/COMMITTED decisions.
    rows = attestation_store.list_rows(
        attestation_store.TABLE_DECISIONS,
        where="status IN ('FAILED', 'PENDING')",
    )
    assert rows == []


def test_no_objection_default_pass_is_an_accepted_normal_outcome(env):
    env.new_room()
    svc = env.service()
    contracts = _service()
    env.set_time(T1)
    request = base_request(
        mode="NO_OBJECTION",
        observation_start=T1,
        observation_end=T2,
        challenge_window_seconds=300,
    )
    request.pop("fee", None)
    case_id = open_case(svc, request=request, request_key="default-pass", now=T1)
    binding = _periodic_binding(
        case_id,
        period_index=None,
        window_start=T1,
        window_end=T2,
        conclusions=["DEFAULT_PASS"],
    )
    ref = _ref(binding)
    c_acc = _one_rule_contract(
        contracts,
        binding=binding,
        condition=_eq(ref, "ACCEPTED"),
        quantity=60.0,
        title="DEFAULT_PASS accepted",
    )
    c_not = _one_rule_contract(
        contracts,
        binding=binding,
        condition=_ne(ref, "ACCEPTED"),
        quantity=70.0,
        title="DEFAULT_PASS not accepted",
    )

    # 11:05 = observation end 11:00 + 300s challenge deadline; no adapter call.
    env.set_time(T2_5)
    report = svc.tick(now=T2_5)
    assert report["errors"] == [] and report.get("pending_failures") == []
    assert report["adapter_calls"] == 0
    assert len(report["no_objection_passes"]) == 1
    claim_id = report["no_objection_passes"][0]["claim_id"]
    claim = svc.get_claim(CLIENT, claim_id, as_of=T2_5)
    assert claim["conclusion"] == "DEFAULT_PASS" and claim["investigated"] is False

    contracts.run_rules(contract_id=c_acc, actor_id="user:alice")
    contracts.run_rules(contract_id=c_not, actor_id="user:alice")
    acc_events = _rule_events(c_acc)
    not_events = _rule_events(c_not)
    assert acc_events[-1]["executed"] is True
    assert acc_events[-1]["condition_evidence"]["reads"] == [{"ref": ref, "value": "ACCEPTED"}]
    assert _deferred(acc_events) == []
    assert not_events[-1]["evaluated"] is True and not_events[-1]["executed"] is False
    assert not_events[-1]["condition_evidence"]["reads"] == [{"ref": ref, "value": "ACCEPTED"}]
    assert (_cash(env, "user:alice"), _cash(env, "user:bob")) == (99_940.0, 100_060.0)
    assert _ledger_count() == 2
    assert (
        attestation_store.list_rows(
            attestation_store.TABLE_DECISIONS,
            where="case_id = ? AND status IN ('FAILED', 'PENDING')",
            params=(case_id,),
        )
        == []
    )
