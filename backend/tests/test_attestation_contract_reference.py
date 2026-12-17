"""Core P3 attestation-reference scenarios.

Design 18 E01 §5/§6/§10, design 13 §5, design 14 §7.  Covers real issued
FOUND/NOT_FOUND statements gating a once rule, accepted_conclusions and
accepted_statement_kinds filtering, pinned vs following bindings across
corrections (as_of views, no rollback), periodic reports via period_index, and
bindings produced by the public candidate helpers.  Security, tamper and
legacy-compatibility scenarios live in the sibling test modules.

All tests use isolated real SQLite rooms and the offline deterministic adapter;
no default database, network or online model is touched.
"""

from __future__ import annotations

import json

import pytest

from attestation_fixture import T1, T2, T3, T4, T5, base_request, env, open_case

from ifrontier.infra.sqlite.contracts import get_contract as get_contract_record
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.services import attestation_reference as reference
from ifrontier.services.attestation_registry import AttestationNotFoundError
from ifrontier.services.economic_explain import explain_contract, explain_contract_execution

from attestation_contract_reference_support import (
    PROTOCOL,
    T1_30,
    T6,
    T7,
    _binding,
    _cash_pair,
    _cash_transfer,
    _claim_count,
    _contract_event_count,
    _contract_event_types,
    _create_rule_contract,
    _eq,
    _issue_claim,
    _ledger_count,
    _ledger_for_event,
    _ref,
    _rule,
    _rule_event_rows,
    _rule_events,
    _service,
    _sha_terms,
    _terms,
)


# ---------------------------------------------------------------------------
# 1. Real issued FOUND claim gates a once rule; atomic payment and evidence
# ---------------------------------------------------------------------------


def test_issued_found_claim_gates_once_rule_payment_and_evidence(env):
    env.new_room()
    svc = env.service()
    contracts = _service()
    env.set_time(T1)

    # A case exists and the contract is activated BEFORE the investigation is
    # run.  Activation must not resolve attestation or require an issued claim.
    case_id = open_case(
        svc,
        request=base_request(mode="EXCEPTION", fee=0.0, challenge_window_seconds=600),
        request_key="found-gate-case",
        now=T1,
    )
    secret = "SECRET-WORKING-PAPER-found-gate"
    binding = {
        "case_id": case_id,
        "observation_start": T1,
        "observation_end": T1_30,
        "protocol_version": PROTOCOL,
        "accept_corrections": False,
        "accepted_conclusions": ["FOUND"],
    }
    ref = _ref(binding)
    terms = _terms(
        [binding],
        [_rule("r1", _eq(ref), [_cash_transfer(100.0)])],
    )
    cid = _create_rule_contract(contracts, terms=terms, title="attestation gated once payment")
    assert get_contract_record(cid).status == "ACTIVE"
    assert svc.adapter_call_count() == 0
    assert _claim_count() == 0
    assert (env.cash("user:alice"), env.cash("user:bob")) == (100_000.0, 100_000.0)

    # (a) No material submitted and no statement issued: not ACCEPTED, no pay.
    contracts.run_rules(contract_id=cid, actor_id="user:alice")
    first = _rule_events(cid)
    assert len(first) == 1
    assert first[0]["evaluated"] is True and first[0]["executed"] is False
    assert first[0]["reason"] == "condition false"
    ev = first[0]["condition_evidence"]
    assert ev["result"] is False
    assert ev["reads"] == [{"ref": ref, "value": "NOT_FOUND"}]
    assert ev["comparisons"][0]["left_value"] == "NOT_FOUND"
    assert ev["comparisons"][0]["right_value"] == "ACCEPTED"
    assert ev["comparisons"][0]["result"] is False
    assert get_contract_record(cid).status == "ACTIVE"
    assert get_contract_record(cid).rule_state == {}
    assert _ledger_count() == 0
    assert (env.cash("user:alice"), env.cash("user:bob")) == (100_000.0, 100_000.0)
    assert svc.adapter_call_count() == 0

    # (b) Material submitted but the investigation has not run: still no claim.
    material = svc.submit_material(
        case_id=case_id,
        actor_id="user:client",
        title=f"{secret} records",
        text=f"{secret} body text",
        content={"signals": ["violation"], "trigger": True},
        visibility="CASE_PARTIES",
        request_key="found-gate-material",
        now=T1,
    )
    material_id = material["material_id"]
    contracts.run_rules(contract_id=cid, actor_id="user:alice")
    second = _rule_events(cid)[-1]
    assert second["executed"] is False
    assert second["condition_evidence"]["reads"] == [{"ref": ref, "value": "NOT_FOUND"}]
    assert _ledger_count() == 0
    assert svc.adapter_call_count() == 0  # the contract engine never calls the adapter

    # (c) Real tick issues the FOUND statement (one adapter call by attestation).
    env.set_time(T1_30)
    report = svc.tick(now=T1_30)
    entries = [r for r in report["exception_reports"] if r.get("case_id") == case_id]
    assert len(entries) == 1
    claim_id = entries[0]["claim_id"]
    claim = svc.get_claim("user:client", claim_id, as_of=T1_30)
    assert claim["conclusion"] == "FOUND" and claim["observation_end"] == T1_30
    adapter_calls_after_issue = svc.adapter_call_count()
    assert adapter_calls_after_issue == 1
    claims_before_run = _claim_count()

    # (d) Condition now resolves ACCEPTED: real run_rules pays exactly once.
    contracts.run_rules(contract_id=cid, actor_id="user:alice")
    executed = _rule_events(cid)[-1]
    assert executed["evaluated"] is True and executed["executed"] is True
    assert executed["runs_before"] == 0 and executed["runs_after"] == 1
    assert executed["completes_contract"] is True
    assert executed["terms_digest"] == _sha_terms(terms)
    assert executed["terms_rules_count"] == 1
    ev = executed["condition_evidence"]
    assert ev["result"] is True
    assert ev["reads"] == [{"ref": ref, "value": "ACCEPTED"}]
    assert ev["comparisons"][0]["left_value"] == "ACCEPTED"
    assert ev["comparisons"][0]["right_value"] == "ACCEPTED"
    assert ev["comparisons"][0]["result"] is True
    # Condition evidence carries only the digest reference + status string.
    ev_text = json.dumps(ev, ensure_ascii=False, sort_keys=True)
    for forbidden in (claim_id, case_id, material_id, secret, "violation"):
        assert forbidden not in ev_text

    row = get_contract_record(cid)
    assert row.status == "SETTLED"
    assert row.rule_state["r1"]["runs"] == 1
    assert _ledger_for_event(executed["settlement_event_id"]) == [
        ("user:alice", -100.0),
        ("user:bob", 100.0),
    ]
    assert (env.cash("user:alice"), env.cash("user:bob")) == (99_900.0, 100_100.0)
    # No adapter call, no new claim, no new attestation payment from contract run.
    assert svc.adapter_call_count() == adapter_calls_after_issue
    assert _claim_count() == claims_before_run
    assert svc.list_payments(observer_id="user:client", case_id=case_id) == []
    # Existing event types only; no new event type or payload field was added.
    types = {t.split(".")[-1].lower() for t in _contract_event_types(cid)}
    assert types <= {
        "contract_created",
        "contract_signed",
        "contract_activated",
        "contract_rule_executed",
        "contract_settled",
        "contract_defaulted",
    }
    assert all("attestation" not in t for t in types)
    assert set(executed) <= {
        "contract_id",
        "rule_id",
        "evaluated",
        "executed",
        "reason",
        "settlement_event_id",
        "executed_at",
        "condition_evidence",
        "transfer_evidence",
        "terms_digest",
        "terms_rules_count",
        "runs_before",
        "runs_after",
        "completes_contract",
    }

    # (e) Explanations: party sees the status; non-party is denied generically.
    explanation = explain_contract_execution(cid, observer="user:alice", rule_id="r1")
    assert explanation["status"] == "ok"
    cond = explanation["condition"]
    assert cond["result"] is True
    assert cond["evidence_status"] == "recorded"
    assert cond.get("redacted") is not True
    assert cond["read_refs"] == [ref]
    recorded = {item["ref"]: item for item in cond["recorded_reads"]}
    assert recorded[ref]["value"] == "ACCEPTED"
    readings = {item["ref"]: item for item in cond["readings"]}
    assert readings[ref]["value"] == "ACCEPTED"
    assert readings[ref]["value_status"] == "recorded"
    assert explanation["execution"]["executed"] is True
    assert explanation["actual"]["cash_total"] == pytest.approx(100.0)
    exp_text = json.dumps(explanation, ensure_ascii=False)
    for forbidden in (claim_id, material_id, secret):
        assert forbidden not in exp_text
    # The condition block itself never names the case either.
    assert case_id not in json.dumps(cond, ensure_ascii=False)

    # Another party (`user:bob`) also sees the status; the outsider is denied.
    buyer_explanation = explain_contract_execution(cid, observer="user:bob", rule_id="r1")
    assert buyer_explanation["status"] == "ok"
    assert {item["ref"]: item for item in buyer_explanation["condition"]["recorded_reads"]}[ref]["value"] == "ACCEPTED"
    denied = explain_contract_execution(cid, observer="user:mallory", rule_id="r1")
    assert denied["status"] == "denied"
    denied_text = json.dumps(denied, ensure_ascii=False)
    for forbidden in (claim_id, case_id, material_id, secret):
        assert forbidden not in denied_text
    # Contract-level explanation: the party sees the executed receipt and cash
    # total; the condition evidence never names the claim/material.
    overview = explain_contract(cid, observer="user:alice")
    assert overview["status"] == "ok"
    assert overview["executed_count"] == 1
    assert overview["actual_totals"]["cash_total"] == pytest.approx(100.0)
    assert [e["execution"]["executed"] for e in overview["executions"]] == [False, False, True]
    overview_text = json.dumps(overview, ensure_ascii=False)
    for forbidden in (claim_id, material_id, secret):
        assert forbidden not in overview_text
    assert explain_contract(cid, observer="user:mallory")["status"] == "denied"
    # Public audience gets no private clause/evidence.
    public = explain_contract(cid, observer="user:mallory", audience="public")
    assert public["status"] == "redacted"

    # (f) Working-paper / statement read boundaries via the contract bridge.
    # The engine could read internally, but the parties get no working papers.
    with pytest.raises(AttestationNotFoundError):
        svc.get_material("user:alice", material_id)
    with pytest.raises(AttestationNotFoundError):
        svc.get_material("user:mallory", material_id)
    with pytest.raises(AttestationNotFoundError):
        svc.get_claim("user:alice", claim_id)  # not a case reader
    restricted = svc.get_claim("user:alice", claim_id, contract_id=cid, as_of=T1_30)
    assert restricted["conclusion"] == "FOUND"
    assert "evidence_refs" not in restricted and "authorized_readers" not in restricted
    assert secret not in json.dumps(restricted, ensure_ascii=False)
    with pytest.raises(AttestationNotFoundError):
        svc.get_claim("user:mallory", claim_id, contract_id=cid, as_of=T1_30)

    # (g) Re-running never pays twice or writes another receipt.
    ledger_after = _ledger_count()
    events_after = _contract_event_count(cid)
    contracts.run_rules(contract_id=cid, actor_id="user:alice")
    contracts.run_rules(contract_id=cid, actor_id="user:alice")
    assert _ledger_count() == ledger_after
    assert _contract_event_count(cid) == events_after
    assert (env.cash("user:alice"), env.cash("user:bob")) == (99_900.0, 100_100.0)

    # (h) Old events without the new optional evidence fields stay unknown: no
    # ACCEPTED value is fabricated from the current attestation state.
    rows = _rule_event_rows(cid)
    assert len(rows) == 3  # two manual condition-false receipts + one executed receipt
    assert [p["executed"] for _e, p in rows] == [False, False, True]
    event_id, payload = rows[-1]
    legacy_payload = dict(payload)
    for key in (
        "condition_evidence",
        "transfer_evidence",
        "terms_digest",
        "terms_rules_count",
        "runs_before",
        "runs_after",
        "completes_contract",
    ):
        legacy_payload.pop(key, None)
    conn = get_connection()
    with conn:
        conn.execute(
            "UPDATE events SET payload_json = ? WHERE event_id = ?",
            (json.dumps(legacy_payload, ensure_ascii=False), event_id),
        )
    legacy = explain_contract_execution(cid, observer="user:alice", rule_id="r1")
    assert legacy["terms"]["verified"] is False
    assert legacy["condition"]["evidence_status"] == "missing"
    assert legacy["condition"]["expression_status"] == "unknown_terms_version"
    legacy_condition_text = json.dumps(legacy["condition"], ensure_ascii=False)
    assert "ACCEPTED" not in legacy_condition_text
    assert "attestation:" not in legacy_condition_text
    assert all(item.get("value_status") != "proven" for item in legacy["condition"]["readings"])
    assert legacy["condition"]["result"] is True  # only the recorded outcome proves the branch
    assert legacy["actual"]["cash_total"] == pytest.approx(100.0)

# ---------------------------------------------------------------------------
# 2. NOT_FOUND / accepted_conclusions / accepted_statement_kinds filtering
# ---------------------------------------------------------------------------


def test_not_found_conclusion_and_accepted_conclusions_gate_payment(env):
    env.new_room()
    svc = env.service()
    contracts = _service()
    case = _issue_claim(env, svc, key="notfound-gate", outcome="NOT_FOUND")
    found_binding = _binding(case, pinned=True, conclusions=["FOUND"])
    any_binding = _binding(case, pinned=True, conclusions=None)
    wrong_kind_binding = _binding(
        case, pinned=True, conclusions=["NOT_FOUND"], kinds=["PERIOD_REPORT"]
    )
    right_kind_binding = _binding(
        case, pinned=True, conclusions=["NOT_FOUND"], kinds=[case["statement_kind"]]
    )
    env.set_time(T2)

    def _make(binding, rule_id):
        return _create_rule_contract(
            contracts,
            terms=_terms([binding], [_rule(rule_id, _eq(_ref(binding)), [_cash_transfer(100.0)])]),
            title=f"attestation {rule_id}",
        )

    c_found = _make(found_binding, "r_found_only")
    c_any = _make(any_binding, "r_any_conclusion")
    c_wrong_kind = _make(wrong_kind_binding, "r_wrong_kind")
    c_right_kind = _make(right_kind_binding, "r_right_kind")

    # FOUND-only whitelist rejects the NOT_FOUND conclusion: NOT_ACCEPTED, no pay.
    contracts.run_rules(contract_id=c_found, actor_id="user:alice")
    ev = _rule_events(c_found)[-1]
    assert ev["evaluated"] is True and ev["executed"] is False
    assert ev["condition_evidence"]["reads"] == [
        {"ref": _ref(found_binding), "value": "NOT_ACCEPTED"}
    ]
    row = get_contract_record(c_found)
    assert row.status == "ACTIVE" and row.rule_state == {}
    assert _ledger_count() == 0
    assert (env.cash("user:alice"), env.cash("user:bob")) == (100_000.0, 100_000.0)

    # Without accepted_conclusions the reference accepts any non-withdrawn/
    # non-expired conclusion, so NOT_FOUND is ACCEPTED and the rule pays.
    contracts.run_rules(contract_id=c_any, actor_id="user:alice")
    ev = _rule_events(c_any)[-1]
    assert ev["executed"] is True
    assert ev["condition_evidence"]["reads"] == [
        {"ref": _ref(any_binding), "value": "ACCEPTED"}
    ]
    assert get_contract_record(c_any).status == "SETTLED"
    assert (env.cash("user:alice"), env.cash("user:bob")) == (99_900.0, 100_100.0)

    # accepted_statement_kinds whitelist is applied by the reference: a kind
    # outside the whitelist is NOT_ACCEPTED; the matching kind is accepted.
    contracts.run_rules(contract_id=c_wrong_kind, actor_id="user:alice")
    ev = _rule_events(c_wrong_kind)[-1]
    assert ev["executed"] is False
    assert ev["condition_evidence"]["reads"] == [
        {"ref": _ref(wrong_kind_binding), "value": "NOT_ACCEPTED"}
    ]
    assert get_contract_record(c_wrong_kind).status == "ACTIVE"
    assert (env.cash("user:alice"), env.cash("user:bob")) == (99_900.0, 100_100.0)

    contracts.run_rules(contract_id=c_right_kind, actor_id="user:alice")
    ev = _rule_events(c_right_kind)[-1]
    assert ev["executed"] is True
    assert ev["condition_evidence"]["reads"] == [
        {"ref": _ref(right_kind_binding), "value": "ACCEPTED"}
    ]
    assert get_contract_record(c_right_kind).status == "SETTLED"
    assert (env.cash("user:alice"), env.cash("user:bob")) == (99_800.0, 100_200.0)
    assert svc.adapter_call_count() == 1  # only the attestation investigation
    assert _claim_count() == 1

# ---------------------------------------------------------------------------
# 3. Corrections: pinned vs following bindings, as_of views, no rollback
# ---------------------------------------------------------------------------


def test_corrections_pinned_following_as_of_and_history_not_rolled_back(env):
    env.new_room()
    svc = env.service()
    contracts = _service()
    case = _issue_claim(env, svc, key="correction-chain", outcome="FOUND")
    old_claim = case["claim_id"]
    material_id = case["material_id"]
    pinned_binding = _binding(case, pinned=True, accept_corrections=False, conclusions=["FOUND"])
    follow_binding = _binding(case, pinned=True, accept_corrections=True, conclusions=["FOUND"])
    pinned_ref = _ref(pinned_binding)
    follow_ref = _ref(follow_binding)
    pinned_terms = _terms(
        [pinned_binding],
        [_rule("r_pin", _eq(pinned_ref), [_cash_transfer(100.0)])],
    )
    follow_terms = _terms(
        [follow_binding],
        [_rule("r_follow", _eq(follow_ref), [_cash_transfer(100.0)])],
    )

    env.set_time(T2)
    b_follow = _create_rule_contract(contracts, terms=follow_terms, title="following paid before correction")
    p_pinned = _create_rule_contract(contracts, terms=pinned_terms, title="pinned paid after correction")
    c_follow = _create_rule_contract(contracts, terms=follow_terms, title="following re-evaluated after correction")

    # Before any correction: the following binding sees the FOUND claim and pays.
    contracts.run_rules(contract_id=b_follow, actor_id="user:alice")
    b_event = _rule_events(b_follow)[-1]
    assert b_event["executed"] is True
    assert b_event["condition_evidence"]["reads"] == [{"ref": follow_ref, "value": "ACCEPTED"}]
    b_settlement = b_event["settlement_event_id"]
    b_event_snapshot = _rule_events(b_follow)
    b_ledger_snapshot = _ledger_for_event(b_settlement)
    b_events_snapshot = _contract_event_types(b_follow)
    assert get_contract_record(b_follow).status == "SETTLED"
    assert (env.cash("user:alice"), env.cash("user:bob")) == (99_900.0, 100_100.0)

    # C is corrected at T3: a new version is appended, nothing deleted or reversed.
    correction1 = svc.correct_statement(
        case_id=case["case_id"],
        actor_id="registry:default",
        new_conclusion="NOT_FOUND",
        reason="replacement evidence changes the conclusion",
        evidence_refs=[material_id],
        request_key="correction-chain-fix-1",
        now=T3,
    )
    new_claim = correction1["claim_id"]
    assert correction1["version"] == 2 and correction1["supersedes_claim_id"] == old_claim
    assert _ledger_count() == 2  # no money moved by the correction
    assert _claim_count() == 2

    env.set_time(T4)
    # Reference-level world views: old as_of still sees the old version; the
    # following binding at T4 sees the correction; the pinned binding stays old.
    follow_at_old_view = reference.resolve_binding(follow_binding, as_of=T2)
    assert follow_at_old_view["claim_id"] == old_claim
    assert follow_at_old_view["conclusion"] == "FOUND" and follow_at_old_view["accepted"] is True
    assert follow_at_old_view["followed_corrections"] is False
    follow_at_new_view = reference.resolve_binding(follow_binding, as_of=T4)
    assert follow_at_new_view["claim_id"] == new_claim
    assert follow_at_new_view["conclusion"] == "NOT_FOUND"
    assert follow_at_new_view["accepted"] is False and follow_at_new_view["followed_corrections"] is True
    pinned_at_new_view = reference.resolve_binding(pinned_binding, as_of=T4)
    assert pinned_at_new_view["claim_id"] == old_claim
    assert pinned_at_new_view["accepted"] is True
    assert pinned_at_new_view["validity_status"] == "SUPERSEDED"
    assert pinned_at_new_view["followed_corrections"] is False

    # Pinned contract pays after the correction: the pinned old version stays
    # authoritative for this contract even though it is SUPERSEDED.
    contracts.run_rules(contract_id=p_pinned, actor_id="user:alice")
    pinned_event = _rule_events(p_pinned)[-1]
    assert pinned_event["executed"] is True
    assert pinned_event["condition_evidence"]["reads"] == [{"ref": pinned_ref, "value": "ACCEPTED"}]
    assert pinned_event["completes_contract"] is True
    assert get_contract_record(p_pinned).status == "SETTLED"
    assert (env.cash("user:alice"), env.cash("user:bob")) == (99_800.0, 100_200.0)

    # Following contract evaluated at T4 uses the corrected NOT_FOUND version,
    # which fails the FOUND-only whitelist: no payment, still ACTIVE.
    contracts.run_rules(contract_id=c_follow, actor_id="user:alice")
    c_t4_event = _rule_events(c_follow)[-1]
    assert c_t4_event["evaluated"] is True and c_t4_event["executed"] is False
    assert c_t4_event["condition_evidence"]["reads"] == [{"ref": follow_ref, "value": "NOT_ACCEPTED"}]
    assert get_contract_record(c_follow).status == "ACTIVE"
    assert get_contract_record(c_follow).rule_state == {}
    assert (env.cash("user:alice"), env.cash("user:bob")) == (99_800.0, 100_200.0)

    # The earlier following payment and its receipt are untouched by the
    # correction: old event, old ledger legs and old explanation remain.
    assert _rule_events(b_follow) == b_event_snapshot
    assert _ledger_for_event(b_settlement) == b_ledger_snapshot
    assert _contract_event_types(b_follow) == b_events_snapshot
    for as_of in (T2, None):
        ex_b = explain_contract_execution(b_follow, observer="user:alice", rule_id="r_follow", as_of=as_of)
        assert ex_b["status"] == "ok"
        assert ex_b["condition"]["result"] is True
        assert {i["ref"]: i for i in ex_b["condition"]["recorded_reads"]}[follow_ref]["value"] == "ACCEPTED"
        assert ex_b["condition"].get("redacted") is not True
        assert ex_b["actual"]["cash_total"] == pytest.approx(100.0)
        b_condition_text = json.dumps(ex_b["condition"], ensure_ascii=False)
        for claim_text in (old_claim, new_claim):
            assert claim_text not in b_condition_text

    # Second correction at T5 reinstates FOUND; the same following contract now
    # pays on its next run.  A previously recorded NOT_ACCEPTED receipt is not
    # rewritten, and no old payment is reversed.
    correction2 = svc.correct_statement(
        case_id=case["case_id"],
        actor_id="registry:default",
        new_conclusion="FOUND",
        reason="original finding reaffirmed on review",
        evidence_refs=[material_id],
        request_key="correction-chain-fix-2",
        now=T5,
    )
    final_claim = correction2["claim_id"]
    assert correction2["version"] == 3 and correction2["supersedes_claim_id"] == new_claim
    env.set_time(T6)
    contracts.run_rules(contract_id=c_follow, actor_id="user:alice")
    c_events = _rule_events(c_follow)
    assert len(c_events) == 2
    assert c_events[0]["executed"] is False
    assert c_events[0]["condition_evidence"]["reads"] == [{"ref": follow_ref, "value": "NOT_ACCEPTED"}]
    assert c_events[1]["executed"] is True
    assert c_events[1]["condition_evidence"]["reads"] == [{"ref": follow_ref, "value": "ACCEPTED"}]
    assert get_contract_record(c_follow).status == "SETTLED"
    assert (env.cash("user:alice"), env.cash("user:bob")) == (99_700.0, 100_300.0)

    # Withdraw the current version at T6: a new following contract sees
    # WITHDRAWN -> NOT_ACCEPTED; a pinned contract to the old version still
    # accepts it.  Already-paid contracts are unaffected.
    svc.withdraw_statement(
        claim_id=final_claim,
        actor_id="registry:default",
        reason="issued in error",
        now=T6,
    )
    env.set_time(T7)
    follow_withdrawn = reference.resolve_binding(follow_binding, as_of=T7)
    assert follow_withdrawn["claim_id"] == final_claim
    assert follow_withdrawn["accepted"] is False
    assert follow_withdrawn["validity_status"] == "WITHDRAWN"
    assert follow_withdrawn["reason"] == "statement_withdrawn"
    pinned_after_withdraw = reference.resolve_binding(pinned_binding, as_of=T7)
    assert pinned_after_withdraw["claim_id"] == old_claim
    assert pinned_after_withdraw["accepted"] is True

    d_follow = _create_rule_contract(contracts, terms=follow_terms, title="new following after withdrawal")
    e_pinned = _create_rule_contract(contracts, terms=pinned_terms, title="new pinned after withdrawal")
    contracts.run_rules(contract_id=d_follow, actor_id="user:alice")
    d_event = _rule_events(d_follow)[-1]
    assert d_event["executed"] is False
    assert d_event["condition_evidence"]["reads"] == [{"ref": follow_ref, "value": "NOT_ACCEPTED"}]
    assert get_contract_record(d_follow).status == "ACTIVE"
    contracts.run_rules(contract_id=e_pinned, actor_id="user:alice")
    e_event = _rule_events(e_pinned)[-1]
    assert e_event["executed"] is True
    assert e_event["condition_evidence"]["reads"] == [{"ref": pinned_ref, "value": "ACCEPTED"}]
    assert get_contract_record(e_pinned).status == "SETTLED"
    assert (env.cash("user:alice"), env.cash("user:bob")) == (99_600.0, 100_400.0)

    # History: one investigation, three claim versions, no rollback, no adapter
    # calls or extra claim versions from contract execution/corrections/reads.
    assert _claim_count() == 3
    assert svc.adapter_call_count() == 1
    assert _ledger_count() == 8  # four real payments (B, P, C, E), two legs each
    assert _rule_events(c_follow)[0] == c_events[0]
    assert get_contract_record(b_follow).rule_state["r_follow"]["runs"] == 1
    assert get_contract_record(p_pinned).rule_state["r_pin"]["runs"] == 1
    # No condition evidence anywhere names a claim or material id.
    for contract_id in (b_follow, p_pinned, c_follow, d_follow, e_pinned):
        for event in _rule_events(contract_id):
            evidence_text = json.dumps(event.get("condition_evidence"), ensure_ascii=False)
            for claim_text in (old_claim, new_claim, final_claim, material_id, case["secret"]):
                assert claim_text not in evidence_text

# ---------------------------------------------------------------------------
# 11. Periodic statements: period_index + consecutive half-open windows
# ---------------------------------------------------------------------------


def test_periodic_binding_uses_period_index_and_half_open_window(env):
    env.new_room()
    svc = env.service()
    contracts = _service()
    env.set_time(T1)
    request = base_request(
        mode="PERIODIC",
        observation_start=T1,
        observation_end=T2,
        report_interval_seconds=1800,
        challenge_window_seconds=300,
        report_grace_seconds=0,
        report_miss_after_seconds=0,
    )
    case_id = open_case(svc, request=request, request_key="periodic-binding-case", now=T1)
    material = svc.submit_material(
        case_id=case_id,
        actor_id="user:client",
        title="SECRET-WORKING-PAPER-periodic records",
        text="SECRET-WORKING-PAPER-periodic body",
        content={"signals": ["compliant"]},
        request_key="periodic-binding-material",
        now=T1,
    )
    env.set_time(T1_30)
    svc.tick(now=T1_30)
    first_claims = svc.list_claims("user:client", case_id, as_of=T1_30)
    assert len(first_claims) == 1
    claim0 = first_claims[0]
    assert claim0["period_index"] == 0 and claim0["conclusion"] == "NOT_FOUND"
    assert claim0["statement_kind"] == "PERIOD_REPORT"
    assert claim0["observation_start"] == T1 and claim0["observation_end"] == T1_30

    # A binding pinned to period 0, including period_index and its half-open window.
    b0 = {
        "case_id": case_id,
        "claim_id": claim0["claim_id"],
        "period_index": 0,
        "observation_start": T1,
        "observation_end": T1_30,
        "protocol_version": PROTOCOL,
        "accept_corrections": False,
        "accepted_conclusions": ["NOT_FOUND"],
    }
    ref0 = _ref(b0)
    # Wrong period_index on the same pinned claim: structural mismatch.
    b_wrong = dict(b0, period_index=1)
    ref_wrong = _ref(b_wrong)
    # Period 1 is not issued yet at T1_30; its unpinned half-open window is
    # [T1_30, T2), with period_index=1.
    b1 = {
        "case_id": case_id,
        "period_index": 1,
        "observation_start": T1_30,
        "observation_end": T2,
        "protocol_version": PROTOCOL,
        "accept_corrections": False,
        "accepted_conclusions": ["NOT_FOUND"],
    }
    ref1 = _ref(b1)

    c0 = _create_rule_contract(
        contracts,
        terms=_terms([b0], [_rule("r0", _eq(ref0), [_cash_transfer(100.0)])]),
        title="period 0 binding",
    )
    c_wrong = _create_rule_contract(
        contracts,
        terms=_terms([b_wrong], [_rule("r_wrong", _eq(ref_wrong), [_cash_transfer(100.0)])]),
        title="wrong period binding",
    )
    c1 = _create_rule_contract(
        contracts,
        terms=_terms([b1], [_rule("r1", _eq(ref1), [_cash_transfer(100.0)])]),
        title="period 1 binding",
    )
    contracts.run_rules(contract_id=c0, actor_id="user:alice")
    ev0 = _rule_events(c0)[-1]
    assert ev0["executed"] is True
    assert ev0["condition_evidence"]["reads"] == [{"ref": ref0, "value": "ACCEPTED"}]
    assert get_contract_record(c0).status == "SETTLED"
    assert _cash_pair(env) == (99_900.0, 100_100.0)

    contracts.run_rules(contract_id=c_wrong, actor_id="user:alice")
    ev_wrong = _rule_events(c_wrong)[-1]
    assert ev_wrong["executed"] is False
    assert ev_wrong["condition_evidence"]["reads"] == [{"ref": ref_wrong, "value": "NOT_FOUND"}]
    assert get_contract_record(c_wrong).status == "ACTIVE"
    assert _cash_pair(env) == (99_900.0, 100_100.0)

    # At T1_30 period 1 does not exist yet: NOT_FOUND, no pay.
    contracts.run_rules(contract_id=c1, actor_id="user:alice")
    ev_early = _rule_events(c1)[-1]
    assert ev_early["executed"] is False
    assert ev_early["condition_evidence"]["reads"] == [{"ref": ref1, "value": "NOT_FOUND"}]
    assert get_contract_record(c1).status == "ACTIVE"
    assert _cash_pair(env) == (99_900.0, 100_100.0)

    # Real tick at T2 issues period 1 (half-open [T1_30, T2)); the same binding
    # now resolves the period-1 statement and pays once.
    env.set_time(T2)
    svc.tick(now=T2)
    claims = svc.list_claims("user:client", case_id, as_of=T2)
    by_period = {c["period_index"]: c for c in claims}
    assert sorted(by_period) == [0, 1]
    assert by_period[1]["observation_start"] == T1_30 and by_period[1]["observation_end"] == T2
    contracts.run_rules(contract_id=c1, actor_id="user:alice")
    ev_late = _rule_events(c1)[-1]
    assert ev_late["executed"] is True
    assert ev_late["condition_evidence"]["reads"] == [{"ref": ref1, "value": "ACCEPTED"}]
    assert get_contract_record(c1).status == "SETTLED"
    assert _cash_pair(env) == (99_800.0, 100_200.0)
    evidence_text = json.dumps(ev_late["condition_evidence"], ensure_ascii=False)
    for forbidden in (claim0["claim_id"], by_period[1]["claim_id"], case_id, material["material_id"], "SECRET-WORKING-PAPER-periodic"):
        assert forbidden not in evidence_text
    assert svc.adapter_call_count() == 2  # exactly two periodic reports
    assert _claim_count() == 2

# ---------------------------------------------------------------------------
# 12. Public candidate helpers produce directly usable bindings; a new contract
#     may bind the correction tip while an old pinned binding keeps its version
# ---------------------------------------------------------------------------


def test_candidate_helpers_and_new_binding_after_correction(env):
    env.new_room()
    svc = env.service()
    contracts = _service()
    case = _issue_claim(env, svc, key="candidate-1", outcome="FOUND")
    old_claim = case["claim_id"]
    material_id = case["material_id"]

    # What a drafting UI obtains from the read-only candidate helpers is a
    # canonical binding that the contract engine accepts as-is.
    candidates = reference.binding_candidates(
        case["case_id"], as_of=T1_30, observer_id="user:client"
    )
    assert len(candidates["candidates"]) == 1
    old_binding = candidates["candidates"][0]["binding"]
    assert old_binding == reference.candidate_binding(old_claim, accept_corrections=False)
    old_ref = _ref(old_binding)
    env.set_time(T2)
    c_old = _create_rule_contract(
        contracts,
        terms=_terms([old_binding], [_rule("r1", _eq(old_ref), [_cash_transfer(100.0)])]),
        title="binding from candidate helper",
    )
    contracts.run_rules(contract_id=c_old, actor_id="user:alice")
    ev = _rule_events(c_old)[-1]
    assert ev["executed"] is True
    assert ev["condition_evidence"]["reads"] == [{"ref": old_ref, "value": "ACCEPTED"}]
    assert get_contract_record(c_old).status == "SETTLED"
    assert _cash_pair(env) == (99_900.0, 100_100.0)

    # A later correction does not silently change this pinned candidate binding.
    correction = svc.correct_statement(
        case_id=case["case_id"],
        actor_id="registry:default",
        new_conclusion="NOT_FOUND",
        reason="replacement evidence changes the conclusion",
        evidence_refs=[material_id],
        request_key="candidate-fix",
        now=T3,
    )
    new_claim = correction["claim_id"]
    env.set_time(T4)
    still_pinned = reference.resolve_binding(old_binding, as_of=T4)
    assert still_pinned["accepted"] is True
    assert still_pinned["claim_id"] == old_claim
    assert still_pinned["validity_status"] == "SUPERSEDED"

    # New candidate discovery exposes the correction tip; a new contract may
    # bind it directly (no conclusion whitelist => NOT_FOUND is accepted).
    candidates_after = reference.binding_candidates(
        case["case_id"], as_of=T4, observer_id="user:client"
    )
    assert len(candidates_after["candidates"]) == 1
    assert candidates_after["candidates"][0]["claim_id"] == new_claim
    new_binding = candidates_after["candidates"][0]["binding"]
    assert new_binding == reference.candidate_binding(new_claim, accept_corrections=False)
    new_ref = _ref(new_binding)
    c_new = _create_rule_contract(
        contracts,
        terms=_terms([new_binding], [_rule("r1", _eq(new_ref), [_cash_transfer(100.0)])]),
        title="new binding from corrected candidate",
    )
    contracts.run_rules(contract_id=c_new, actor_id="user:alice")
    ev = _rule_events(c_new)[-1]
    assert ev["executed"] is True
    assert ev["condition_evidence"]["reads"] == [{"ref": new_ref, "value": "ACCEPTED"}]
    assert get_contract_record(c_new).status == "SETTLED"
    assert _cash_pair(env) == (99_800.0, 100_200.0)
    assert svc.adapter_call_count() == 1
    assert _claim_count() == 2
