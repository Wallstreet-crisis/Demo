"""Compatibility, privacy and non-recursion scenarios for P3.

Design 18 E01 §5/§6/§10, design 14 §7.  Contracts without bindings or
``attestation:`` references must not read attestation at all and must keep
their previous rule/manual-settle/explanation behaviour; old events without
the new optional evidence fields stay honestly unknown; parties see only the
condition status while non-parties keep the existing redaction/denial; and
contract execution never triggers certification or recursion.

All tests use isolated real SQLite rooms and the offline deterministic adapter;
no default database, network or online model is touched.
"""

from __future__ import annotations

import json

import pytest

from attestation_fixture import T1, T2, T3, T4, env

from ifrontier.infra.sqlite.contracts import get_contract as get_contract_record
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.services import attestation_reference as reference
from ifrontier.services.attestation_registry import AttestationNotFoundError
from ifrontier.services.economic_explain import explain_contract_execution
from ifrontier.services.explanations.access import redact_rule_executed_payload

from attestation_contract_reference_support import (
    _binding,
    _cash_pair,
    _cash_transfer,
    _claim_count,
    _create_rule_contract,
    _eq,
    _issue_claim,
    _ledger_count,
    _ref,
    _rule,
    _rule_event_rows,
    _rule_events,
    _service,
    _terms,
)


# ---------------------------------------------------------------------------
# 8. Legacy contracts + manual settle: attestation is never read
# ---------------------------------------------------------------------------


def test_legacy_contracts_never_read_attestation_and_manual_settle_is_unchanged(env, monkeypatch):
    env.new_room()
    contracts = _service()
    env.set_time(T1)
    calls: list[tuple[tuple, dict]] = []

    def _boom(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("attestation reference module must not be called for legacy contracts")

    for name in ("normalize_binding", "binding_digest", "extract_contract_bindings", "resolve_binding"):
        monkeypatch.setattr(reference, name, _boom)

    # (1) Ordinary rule contract with a live numeric cash condition.
    cash_terms = {
        "rules": [
            _rule(
                "r_cash",
                {"op": ">=", "left": {"var": "cash:user:alice"}, "right": 1000},
                [_cash_transfer(100.0)],
            )
        ]
    }
    c_cash = _create_rule_contract(contracts, terms=cash_terms, title="legacy cash condition")
    contracts.run_rules(contract_id=c_cash, actor_id="user:alice")
    ev = _rule_events(c_cash)[-1]
    assert ev["executed"] is True
    assert ev["condition_evidence"]["reads"] == [{"ref": "cash:user:alice", "value": 100_000.0}]
    assert ev["condition_evidence"]["comparisons"][0]["result"] is True
    assert "attestation:" not in json.dumps(ev["condition_evidence"])
    assert get_contract_record(c_cash).status == "SETTLED"
    assert _cash_pair(env) == (99_900.0, 100_100.0)
    ex = explain_contract_execution(c_cash, observer="user:alice", rule_id="r_cash")
    assert ex["status"] == "ok" and ex["condition"]["result"] is True
    assert ex["condition"].get("redacted") is not True
    assert ex["condition"]["read_refs"] == ["cash:user:alice"]
    assert ex["condition"]["recorded_reads"] == [{"ref": "cash:user:alice", "value": 100_000.0}]

    # (2) Plain unconditional once rule: same execution evidence shape.
    plain_terms = {"rules": [_rule("r_true", True, [_cash_transfer(100.0)])]}
    c_plain = _create_rule_contract(contracts, terms=plain_terms, title="legacy unconditional rule")
    contracts.run_rules(contract_id=c_plain, actor_id="user:alice")
    ev = _rule_events(c_plain)[-1]
    assert ev["executed"] is True
    assert ev["condition_evidence"]["result"] is True
    assert ev["condition_evidence"].get("reads", []) == []
    assert get_contract_record(c_plain).status == "SETTLED"
    assert _cash_pair(env) == (99_800.0, 100_200.0)

    # (3) Manual settle service contract with only top-level transfers.
    manual_terms = {"transfers": [_cash_transfer(50.0)]}
    c_manual = _create_rule_contract(
        contracts, terms=manual_terms, title="legacy manual settle", kind="SERVICE"
    )
    assert _rule_events(c_manual) == []
    contracts.settle_contract(contract_id=c_manual, actor_id="user:alice")
    assert get_contract_record(c_manual).status == "SETTLED"
    assert _cash_pair(env) == (99_750.0, 100_250.0)
    manual_ex = explain_contract_execution(c_manual, observer="user:alice")
    assert manual_ex["status"] == "ok"
    assert manual_ex["condition"]["result"] is None
    assert manual_ex["condition"]["expression_status"] == "not_applicable"
    assert manual_ex["actual"]["cash_total"] == pytest.approx(50.0)
    assert "attestation" not in json.dumps(manual_ex, ensure_ascii=False)

    # None of the legacy create/sign/activate/run/settle/explain paths touched
    # the attestation reference module.
    assert calls == []

    # (4) An old event without condition/transfer evidence stays on the explicit
    # unknown path (no fabricated read values), while the ledger still proves
    # the actual payment.
    rows = _rule_event_rows(c_cash)
    assert len(rows) == 1
    event_id, payload = rows[0]
    assert payload["executed"] is True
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
    legacy = explain_contract_execution(c_cash, observer="user:alice", rule_id="r_cash")
    assert legacy["terms"]["verified"] is False
    assert legacy["condition"]["evidence_status"] == "missing"
    assert legacy["condition"]["expression_status"] == "unknown_terms_version"
    assert legacy["condition"]["readings"] == []
    assert legacy["condition"]["result"] is True
    assert legacy["actual"]["cash_total"] == pytest.approx(100.0)
    legacy_text = json.dumps(legacy["condition"], ensure_ascii=False)
    assert "attestation:" not in legacy_text
    assert "ACCEPTED" not in legacy_text
    assert calls == []

    # (5) With only condition evidence stripped (terms digest retained), the
    # cash read is honestly unknown while the execution branch is still proven.
    stripped = dict(payload)
    stripped.pop("condition_evidence", None)
    with conn:
        conn.execute(
            "UPDATE events SET payload_json = ? WHERE event_id = ?",
            (json.dumps(stripped, ensure_ascii=False), event_id),
        )
    partial = explain_contract_execution(c_cash, observer="user:alice", rule_id="r_cash")
    assert partial["condition"]["evidence_status"] == "missing"
    assert partial["condition"]["expression_status"] == "proven_terms_snapshot"
    assert partial["condition"]["readings"][0]["value"] is None
    assert partial["condition"]["readings"][0]["value_status"] == "unknown"
    assert partial["actual"]["cash_total"] == pytest.approx(100.0)
    assert calls == []

# ---------------------------------------------------------------------------
# 9. Party-visible vs non-party redacted evidence; two correction worlds
# ---------------------------------------------------------------------------


def test_party_visible_non_party_redacted_and_two_world_evidence(env):
    env.new_room()
    svc = env.service()
    contracts = _service()
    case = _issue_claim(env, svc, key="two-world", outcome="FOUND")
    old_claim = case["claim_id"]
    material_id = case["material_id"]
    secret = case["secret"]
    follow_binding = _binding(
        case, pinned=False, accept_corrections=True, conclusions=["FOUND"]
    )
    ref = _ref(follow_binding)
    terms = _terms(
        [follow_binding], [_rule("r1", _eq(ref), [_cash_transfer(100.0)])]
    )
    env.set_time(T2)
    world_before = _create_rule_contract(contracts, terms=terms, title="world before correction")
    world_after = _create_rule_contract(contracts, terms=terms, title="world after correction")
    contracts.run_rules(contract_id=world_before, actor_id="user:alice")

    correction = svc.correct_statement(
        case_id=case["case_id"],
        actor_id="registry:default",
        new_conclusion="NOT_FOUND",
        reason="replacement evidence changes the conclusion",
        evidence_refs=[material_id],
        request_key="two-world-correction",
        now=T3,
    )
    new_claim = correction["claim_id"]
    env.set_time(T4)
    contracts.run_rules(contract_id=world_after, actor_id="user:alice")
    before_payload = _rule_events(world_before)[-1]
    after_payload = _rule_events(world_after)[-1]
    assert before_payload["executed"] is True and after_payload["executed"] is False
    assert before_payload["condition_evidence"]["reads"] == [{"ref": ref, "value": "ACCEPTED"}]
    assert after_payload["condition_evidence"]["reads"] == [{"ref": ref, "value": "NOT_ACCEPTED"}]

    # Non-party (and the unauthenticated compatibility observer) sees the
    # condition outcome but the attestation reference and comparison values are
    # withheld with the existing insufficient_permission policy.
    redacted_before = redact_rule_executed_payload(before_payload, "user:mallory", contract_id=world_before)
    redacted_after = redact_rule_executed_payload(after_payload, "user:mallory", contract_id=world_after)
    for redacted in (redacted_before, redacted_after):
        ev = redacted["condition_evidence"]
        assert ev["reads"] == [
            {
                "ref": ref,
                "value": None,
                "value_status": "insufficient_permission",
                "permission": "insufficient_permission",
                "redacted": True,
            }
        ]
        comparison = ev["comparisons"][0]
        assert comparison["left_value"] is None
        assert comparison["right_value"] is None
        assert comparison["result"] is None
        assert comparison.get("redacted") is True
        assert ev.get("redacted") is True
        text = json.dumps(redacted, ensure_ascii=False)
        for forbidden in (old_claim, new_claim, case["case_id"], material_id, secret):
            assert forbidden not in text
    anonymous = redact_rule_executed_payload(before_payload, None, contract_id=world_before)
    assert anonymous["condition_evidence"]["reads"][0]["value"] is None
    assert anonymous["condition_evidence"]["reads"][0]["value_status"] == "insufficient_permission"

    # Two-world privacy: the attestation-specific redacted evidence is identical
    # in both worlds (same digest, same withheld status); only the overall
    # contract outcome already exposed by the receipt differs.
    assert redacted_before["condition_evidence"]["reads"] == redacted_after["condition_evidence"]["reads"]
    assert redacted_before["condition_evidence"]["comparisons"] == redacted_after["condition_evidence"]["comparisons"]
    assert redacted_before["condition_evidence"]["result"] is True
    assert redacted_after["condition_evidence"]["result"] is False

    # Contract parties see the recorded status in both worlds; nothing in the
    # condition evidence names a claim, case, material or working paper.
    party_before = redact_rule_executed_payload(before_payload, "user:alice", contract_id=world_before)
    party_after = redact_rule_executed_payload(after_payload, "user:alice", contract_id=world_after)
    assert party_before["condition_evidence"]["reads"][0]["value"] == "ACCEPTED"
    assert party_after["condition_evidence"]["reads"][0]["value"] == "NOT_ACCEPTED"
    assert party_before["condition_evidence"].get("redacted") is not True
    assert party_after["condition_evidence"].get("redacted") is not True
    for payload in (party_before, party_after):
        text = json.dumps(payload["condition_evidence"], ensure_ascii=False)
        for forbidden in (old_claim, new_claim, case["case_id"], material_id, secret):
            assert forbidden not in text

    # Explanations: parties see the status; non-parties get the generic denial.
    ex_before = explain_contract_execution(world_before, observer="user:alice", rule_id="r1")
    ex_after = explain_contract_execution(world_after, observer="user:alice", rule_id="r1")
    assert ex_before["status"] == "ok" and ex_before["condition"]["result"] is True
    assert ex_after["status"] == "ok" and ex_after["condition"]["result"] is False
    assert ex_before["condition"].get("redacted") is not True
    assert ex_after["condition"].get("redacted") is not True
    assert {i["ref"]: i for i in ex_before["condition"]["recorded_reads"]}[ref]["value"] == "ACCEPTED"
    assert {i["ref"]: i for i in ex_after["condition"]["recorded_reads"]}[ref]["value"] == "NOT_ACCEPTED"
    for ex in (ex_before, ex_after):
        cond_text = json.dumps(ex["condition"], ensure_ascii=False)
        full_text = json.dumps(ex, ensure_ascii=False)
        for forbidden in (old_claim, new_claim, case["case_id"], material_id, secret):
            assert forbidden not in cond_text
        for forbidden in (old_claim, new_claim, material_id, secret):
            assert forbidden not in full_text
        assert "ACCEPTED" in cond_text  # party sees the status word

    denied_before = explain_contract_execution(world_before, observer="user:mallory", rule_id="r1")
    denied_after = explain_contract_execution(world_after, observer="user:mallory", rule_id="r1")
    assert denied_before["status"] == "denied" and denied_before == denied_after
    for forbidden in (old_claim, new_claim, case["case_id"], material_id, secret):
        assert forbidden not in json.dumps(denied_before, ensure_ascii=False)

    # Working papers/statements: parties may read only the restricted bound
    # statement through the contract; non-parties and everyone's working papers
    # remain denied.  The contract bridge never grants raw materials.
    with pytest.raises(AttestationNotFoundError):
        svc.get_material("user:alice", material_id)
    with pytest.raises(AttestationNotFoundError):
        svc.get_material("user:mallory", material_id)
    with pytest.raises(AttestationNotFoundError):
        svc.get_claim("user:alice", old_claim)  # not a case reader
    restricted_before = svc.get_claim("user:alice", old_claim, contract_id=world_before, as_of=T2)
    assert restricted_before["conclusion"] == "FOUND"
    assert "evidence_refs" not in restricted_before and "authorized_readers" not in restricted_before
    assert secret not in json.dumps(restricted_before, ensure_ascii=False)
    restricted_after = svc.get_claim("user:alice", new_claim, contract_id=world_after, as_of=T4)
    assert restricted_after["conclusion"] == "NOT_FOUND"
    assert "evidence_refs" not in restricted_after
    assert secret not in json.dumps(restricted_after, ensure_ascii=False)
    with pytest.raises(AttestationNotFoundError):
        svc.get_claim("user:mallory", old_claim, contract_id=world_before, as_of=T2)

    assert svc.adapter_call_count() == 1
    assert _cash_pair(env) == (99_900.0, 100_100.0)
    assert _ledger_count() == 2
    assert _claim_count() == 2

# ---------------------------------------------------------------------------
# 10. No recursion: contract execution never triggers certification
# ---------------------------------------------------------------------------


def test_contract_condition_never_triggers_certification_or_recursion(env):
    env.new_room()
    svc = env.service()
    contracts = _service()
    contract_id = "attest-cycle-contract-1"
    # The certification case's object_ref points at the very contract that
    # references it: resolution still only reads the committed claim.
    case = _issue_claim(
        env, svc, key="cycle-1", outcome="FOUND", object_ref=f"contract:{contract_id}"
    )
    case_before = svc.get_case("user:client", case["case_id"])
    binding = _binding(case, pinned=True, conclusions=["FOUND"])
    ref = _ref(binding)
    terms = _terms([binding], [_rule("r1", _eq(ref), [_cash_transfer(100.0)])])
    env.set_time(T2)
    cid = _create_rule_contract(
        contracts, terms=terms, contract_id=contract_id, title="contract referenced by its case"
    )
    assert cid == contract_id
    contracts.run_rules(contract_id=cid, actor_id="user:alice")
    ev = _rule_events(cid)[-1]
    assert ev["executed"] is True
    assert ev["condition_evidence"]["reads"] == [{"ref": ref, "value": "ACCEPTED"}]
    assert get_contract_record(cid).status == "SETTLED"
    assert _cash_pair(env) == (99_900.0, 100_100.0)

    # No certification/recursion: one adapter call (the original investigation),
    # one claim, unchanged case, no attestation event/payment from run_rules.
    assert svc.adapter_call_count() == 1
    assert _claim_count() == 1
    assert svc.list_payments(observer_id="user:client", case_id=case["case_id"]) == []
    case_after = svc.get_case("user:client", case["case_id"])
    assert case_after["status"] == case_before["status"]
    assert [c["claim_id"] for c in case_after["claims"]] == [c["claim_id"] for c in case_before["claims"]]
    assert case_after["current_claims"] == case_before["current_claims"]

    # Running the contract again neither recurses, re-certifies, nor pays twice.
    contracts.run_rules(contract_id=cid, actor_id="user:alice")
    assert _cash_pair(env) == (99_900.0, 100_100.0)
    assert _claim_count() == 1
    assert svc.adapter_call_count() == 1
    assert len(_rule_events(cid)) == 1
