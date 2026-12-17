"""P2 boundaries: clause-version tamper, old-archive degradation, disclosure.

Companion file ``test_settlement_evidence_parity.py`` covers the manual/rule
evidence parity and period/completion markers.  Shared helpers live in
``settlement_evidence_support.py``.

These tests check that a ``terms_digest`` mismatch or a contract-row rewrite
after execution becomes conflict/unknown (never ``verified``), that legacy
events without the new fields stay on the explicit unknown path, and that the
new evidence fields follow the existing observer-scoped minimal disclosure
(payer owner sees real reads; other parties see the outcome with private values
redacted; non-parties are denied; public audiences are redacted).

Every test uses a real isolated SQLite room (``tmp_path`` + ``room_id_var``),
the real ``ContractService``, real ledger/rights helpers and the real
explanation services.  No model, network or default database is used.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
TESTS = Path(__file__).resolve().parent
for _path in (SRC, TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from ifrontier.infra.sqlite.contracts import get_contract as get_contract_row  # noqa: E402
from ifrontier.infra.sqlite.db import get_connection  # noqa: E402
from ifrontier.infra.sqlite.ledger import create_account  # noqa: E402
from ifrontier.services.economic_explain import (  # noqa: E402
    explain_contract,
    explain_contract_execution,
    explain_settlement_event,
)
from ifrontier.services.explanations.access import redact_rule_executed_payload  # noqa: E402
from settlement_evidence_support import (  # noqa: E402
    T0,
    T1,
    _blob,
    _cash,
    _create_contract,
    _events,
    _fingerprint,
    _ledger_rows,
    _manual_contract,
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
# 5. Clause version binding: DRAFT amendment, tampering, legacy/old events
# ---------------------------------------------------------------------------


def test_terms_digest_binds_amended_clause_and_flags_tampering(env):
    # --- (a) DRAFT AMEND before activation: digest matches the effective v2 ---
    env.new_room()
    env.set_time(T0)
    create_account("user:alice", owner_type="user", initial_cash=10000.0)
    create_account("user:bob", owner_type="user", initial_cash=0.0)
    service = _service()
    v1_rules = [
        _rule(
            "r1",
            [_transfer("user:alice", "user:bob", 50.0)],
            condition={"op": ">=", "left": {"var": "cash:user:alice"}, "right": 500},
        )
    ]
    v2_rules = [
        _rule(
            "r1",
            [_transfer("user:alice", "user:bob", 60.0)],
            condition={"op": ">=", "left": {"var": "cash:user:alice"}, "right": 550},
        )
    ]
    cid = _create_contract(
        service,
        terms={"rules": v1_rules},
        parties=["user:alice", "user:bob"],
        required_signers=["user:alice", "user:bob"],
        creator="user:alice",
        activate=False,
    )
    proposal_id = service.create_proposal(
        contract_id=cid,
        proposal_type="AMEND",
        proposer="user:alice",
        details={"terms": {"rules": v2_rules}},
    )
    assert service.approve_proposal(contract_id=cid, proposal_id=proposal_id, approver="user:alice")["applied"] is False
    assert service.approve_proposal(contract_id=cid, proposal_id=proposal_id, approver="user:bob")["applied"] is True
    service.activate_contract(contract_id=cid, actor_id="user:alice")
    env.set_time(T1)
    service.run_rules(contract_id=cid, actor_id="user:alice")

    row_terms = json.loads(get_contract_row(cid).terms_json)
    assert row_terms == {"rules": v2_rules}
    assert row_terms != {"rules": v1_rules}
    assert _cash("user:alice") == pytest.approx(9940.0)
    assert _cash("user:bob") == pytest.approx(60.0)
    rows = _rule_events(cid)
    assert len(rows) == 1
    payload = rows[0]["payload"]
    assert payload["terms_digest"] == _sha_terms(row_terms)
    assert payload["terms_digest"] != _sha_terms({"rules": v1_rules})
    assert payload["terms_rules_count"] == 1

    explained = explain_contract_execution(cid, observer="user:alice", rule_id="r1")
    assert explained["terms"]["status"] == "proven"
    assert explained["terms"]["verified"] is True
    assert explained["terms"]["binding_status"] == "verified"
    assert explained["terms"]["version"] == "derived:2"
    assert explained["terms"]["rule"]["condition"]["right"] == 550
    assert explained["terms"]["rule"]["actions"]["transfers"][0]["quantity"] == 60.0
    assert explained["terms_binding"]["status"] == "verified"
    assert explained["terms_binding"]["selected_snapshot"]["version"] == "derived:2"
    assert explained["terms_binding"]["current_row"]["matches_recorded"] is True
    assert explained["terms_binding"]["last_logged_snapshot_before_target"]["version"] == "derived:2"
    assert "digests" not in explained["terms_binding"]
    assert explained["formula"]["source"] == "transfer_evidence"
    assert explained["formula"]["cash_total"] == pytest.approx(60.0)
    assert explained["actual"]["cash_total"] == pytest.approx(60.0)
    assert explained["completion"]["status"] == "verified"
    assert explained["condition"]["readings"][0]["value"] == pytest.approx(10000.0)

    # --- (b) Contract row rewritten after execution (fault injection) --------
    tampered_terms = {
        "rules": [
            _rule(
                "r1",
                [_transfer("user:alice", "user:bob", 999.0)],
                condition={"op": ">=", "left": {"var": "cash:user:alice"}, "right": 1},
            )
        ]
    }
    conn = get_connection()
    with conn:
        conn.execute(
            "UPDATE contracts SET terms_json = ? WHERE contract_id = ?",
            (json.dumps(tampered_terms, ensure_ascii=False), cid),
        )
    # Tampering the row is not an execution: no new payment or receipt.
    assert _cash("user:alice") == pytest.approx(9940.0)
    assert len(_rule_events(cid)) == 1
    tampered = explain_contract_execution(cid, observer="user:alice", rule_id="r1")
    assert tampered["terms"]["status"] == "conflict"
    assert tampered["terms"]["verified"] is False
    assert tampered["terms"]["binding_status"] == "mismatch"
    assert tampered["terms_binding"]["status"] == "mismatch"
    assert tampered["terms_binding"]["verified"] is False
    assert tampered["terms_binding"]["current_row"]["matches_recorded"] is False
    assert tampered["terms_binding"]["last_logged_snapshot_before_target"]["matches_recorded"] is True
    assert tampered["terms_binding"]["digests"]["recorded"] == payload["terms_digest"]
    assert tampered["terms_binding"]["digests"]["current_row"] == _sha_terms(tampered_terms)
    assert tampered["terms"]["rule"] is None
    assert tampered["terms"]["snapshot"] is None
    assert tampered["condition"]["expression_status"] == "unknown_terms_version"
    assert tampered["condition"]["result"] is True  # event path still proves the branch
    conflict_codes = {item["code"] for item in tampered["evidence_conflicts"]}
    assert "terms_digest_mismatch" in conflict_codes
    unknown_codes = {item["code"] for item in tampered["unknowns"]}
    assert {"terms_digest_mismatch", "terms_version_unverified"} <= unknown_codes
    assert "terms_digest_mismatch" in tampered["coverage"]["missing"]
    assert tampered["coverage"]["degraded"] is True
    assert tampered["coverage"]["complete"] is False
    assert tampered["coverage"]["full_historical_evidence"] is False
    assert "条款版本不可证明" in tampered["summary"]
    # Amounts proven by the committed ledger/evidence survive; the tampered 999
    # clause amount is never asserted.
    assert tampered["formula"]["cash_total"] == pytest.approx(60.0)
    assert tampered["actual"]["cash_total"] == pytest.approx(60.0)
    # A version conflict is conservative: the committed legs are not promoted
    # to an unconflicted "paid" claim while the clause evidence disagrees.
    assert tampered["actual"]["state"] == "evidence_conflict"
    assert tampered["claims"]["can_claim_money_arrived"] is False
    assert tampered["actual"]["scaled_legs_ledger_matches"] is True
    assert "999" not in _blob(tampered["formula"])
    assert "999" not in _blob(tampered["actual"])
    assert "999" not in tampered["summary"]
    # Explanation is read-only and stable.
    before = _fingerprint()
    assert explain_contract_execution(cid, observer="user:alice", rule_id="r1") == tampered
    assert _fingerprint() == before

    # --- (c) Tampered event digest / corrupted digest -> mismatch conflict ---
    env.new_room()
    env.set_time(T0)
    create_account("user:payer", owner_type="user", initial_cash=100.0)
    create_account("user:payee", owner_type="user", initial_cash=0.0)
    service = _service()
    cid = _rule_contract(
        service,
        rules=[
            _rule(
                "r1",
                [_transfer("user:payer", "user:payee", 25.0)],
                condition={"op": ">=", "left": {"var": "cash:user:payer"}, "right": 50},
            )
        ],
        parties=["user:payer", "user:payee"],
        required_signers=["user:payer", "user:payee"],
        creator="user:payer",
    )
    service.run_rules(contract_id=cid, actor_id="user:payer")
    rule_row = _rule_events(cid)[0]
    original_payload = json.loads(json.dumps(rule_row["payload"]))
    assert original_payload["terms_digest"] == _sha_terms(json.loads(get_contract_row(cid).terms_json))

    def _write_payload(payload: dict) -> None:
        with get_connection() as write_conn:
            write_conn.execute(
                "UPDATE events SET payload_json = ? WHERE event_id = ?",
                (json.dumps(payload, ensure_ascii=False), rule_row["event_id"]),
            )

    corrupt_payload = json.loads(json.dumps(original_payload))
    corrupt_payload["terms_digest"] = "corrupt-not-a-sha256"
    _write_payload(corrupt_payload)
    corrupt = explain_contract_execution(cid, observer="user:payer", rule_id="r1")
    assert corrupt["terms"]["status"] == "conflict"
    assert corrupt["terms"]["verified"] is False
    assert corrupt["terms"]["binding_status"] == "mismatch"
    assert corrupt["terms_binding"]["current_row"]["matches_recorded"] is False
    assert "terms_digest_mismatch" in {item["code"] for item in corrupt["evidence_conflicts"]}
    assert corrupt["formula"]["source"] == "transfer_evidence"
    assert corrupt["formula"]["cash_total"] == pytest.approx(25.0)
    assert corrupt["actual"]["cash_total"] == pytest.approx(25.0)
    assert corrupt["coverage"]["degraded"] is True

    # A wrong-but-well-formed digest behaves the same way.
    wrong_payload = json.loads(json.dumps(original_payload))
    wrong_payload["terms_digest"] = "0" * 64
    _write_payload(wrong_payload)
    wrong = explain_contract_execution(cid, observer="user:payer", rule_id="r1")
    assert wrong["terms"]["status"] == "conflict"
    assert wrong["terms"]["verified"] is False
    assert "terms_digest_mismatch" in {item["code"] for item in wrong["evidence_conflicts"]}

    # Deleting the digest degrades to unverified (not verified, not a mismatch).
    deleted_payload = json.loads(json.dumps(original_payload))
    deleted_payload.pop("terms_digest", None)
    _write_payload(deleted_payload)
    no_digest = explain_contract_execution(cid, observer="user:payer", rule_id="r1")
    assert no_digest["terms"]["status"] == "unverified_no_digest"
    assert no_digest["terms"]["verified"] is False
    assert no_digest["terms_binding"]["status"] == "unverified_no_digest"
    assert no_digest["terms_binding"]["verified"] is False
    assert "digests" in no_digest["terms_binding"]
    assert "terms_digest_mismatch" not in {item["code"] for item in no_digest["evidence_conflicts"]}
    assert "terms_version_unverified" in {item["code"] for item in no_digest["unknowns"]}
    assert no_digest["terms"]["rule"] is None
    assert no_digest["condition"]["expression_status"] == "unknown_terms_version"
    assert no_digest["coverage"]["degraded"] is True
    # The committed ledger/evidence still proves the actual payment.
    assert no_digest["formula"]["source"] == "transfer_evidence"
    assert no_digest["formula"]["cash_total"] == pytest.approx(25.0)
    assert no_digest["actual"]["cash_total"] == pytest.approx(25.0)
    assert no_digest["actual"]["state"] == "paid"

    # Legacy event: none of the new optional fields exist. Everything new stays
    # on the explicit unknown path; only event outcome + ledger are asserted.
    legacy_payload = json.loads(json.dumps(original_payload))
    for key in (
        "terms_digest",
        "terms_rules_count",
        "runs_before",
        "runs_after",
        "completes_contract",
        "transfer_evidence",
        "condition_evidence",
    ):
        legacy_payload.pop(key, None)
    _write_payload(legacy_payload)
    legacy = explain_contract_execution(cid, observer="user:payer", rule_id="r1")
    assert legacy["terms"]["status"] == "unverified_no_digest"
    assert legacy["terms"]["verified"] is False
    assert legacy["terms_binding"]["status"] == "unverified_no_digest"
    assert legacy["completion"]["status"] == "unverified"
    assert legacy["completion"]["runs"]["status"] == "unverified"
    assert legacy["completion"]["runs"]["recorded"] == {"runs_before": None, "runs_after": None}
    assert legacy["completion"]["completes_contract"]["recorded"] is None
    assert legacy["completion"]["completes_contract"]["derived"] is None
    legacy_codes = {item["code"] for item in legacy["unknowns"]}
    assert {
        "terms_version_unverified",
        "transfer_evidence_not_recorded",
        "completion_evidence_not_recorded",
    } <= legacy_codes
    assert legacy["transfer_evidence"]["present"] is False
    assert legacy["transfer_evidence"]["source"] == "not_recorded"
    assert legacy["condition"]["evidence_status"] == "missing"
    assert legacy["condition"]["expression_status"] == "unknown_terms_version"
    # Without a digest the clause expression is unproven, so no read placeholders
    # are invented; the event outcome still proves the branch result.
    assert legacy["condition"]["readings"] == []
    assert legacy["condition"]["result"] is True
    assert legacy["formula"]["source"] == "execution_path_without_terms"
    assert legacy["formula"]["cash_total"] == pytest.approx(25.0)
    assert legacy["actual"]["state"] == "paid"
    assert legacy["actual"]["cash_total"] == pytest.approx(25.0)
    assert legacy["coverage"]["degraded"] is True
    for code in (
        "terms_version_unverified",
        "transfer_evidence_not_recorded",
        "completion_evidence_not_recorded",
    ):
        assert code in legacy["coverage"]["missing"]
    # Old events are never back-filled from the current row/ledger beyond what
    # the event path + committed ledger already prove.
    assert explain_contract_execution(cid, observer="user:payer", rule_id="r1") == legacy


# ---------------------------------------------------------------------------
# 6. Minimal disclosure for the new evidence fields
# ---------------------------------------------------------------------------


def test_new_evidence_fields_follow_minimal_disclosure(env):
    env.new_room()
    env.set_time(T0)
    create_account("user:payer", owner_type="user", initial_cash=13750.0)
    create_account("user:payee", owner_type="user", initial_cash=10000.0)
    create_account("user:other", owner_type="user", initial_cash=10000.0)
    create_account("user:mallory", owner_type="user", initial_cash=0.0)
    service = _service()
    condition = {"op": ">=", "left": {"var": "cash:user:payer"}, "right": 5000}
    quantity = {"expr": {"op": "mul", "args": [{"var": "cash:user:payer"}, 2]}}
    terms = {
        "rules": [
            _rule(
                "r_private",
                [_transfer("user:payer", "user:payee", quantity)],
                condition=condition,
            )
        ],
        "default_policy": {"params": {"min_fill_ratio": 1.0}},
    }
    cid = _create_contract(
        service,
        terms=terms,
        parties=["user:payer", "user:payee", "user:other"],
        required_signers=["user:payer", "user:payee"],
        creator="user:payer",
    )
    service.run_rules(contract_id=cid, actor_id="user:payer")

    assert get_contract_row(cid).status == "DEFAULTED"
    assert _cash("user:payer") == pytest.approx(13750.0)
    assert _cash("user:payee") == pytest.approx(10000.0)
    assert _ledger_rows() == []
    rule_row = _rule_events(cid)[0]
    raw_payload = rule_row["payload"]
    sid = raw_payload["settlement_event_id"]
    assert raw_payload["transfer_evidence"]["quantity_reads"][0]["quantity"] == pytest.approx(27500.0)
    assert raw_payload["transfer_evidence"]["quantity_reads"][0]["reads"][0]["value"] == pytest.approx(13750.0)
    assert len(raw_payload["terms_digest"]) == 64
    assert "terms" not in raw_payload
    raw_blob_before = _blob(raw_payload)
    assert "13750" in raw_blob_before and "27500" in raw_blob_before
    assert "insufficient_cash" in raw_blob_before

    before = _fingerprint()
    payer = explain_contract_execution(cid, observer="user:payer", rule_id="r_private")
    payee = explain_contract_execution(cid, observer="user:payee", rule_id="r_private")
    other = explain_contract_execution(cid, observer="user:other", rule_id="r_private")
    assert _fingerprint() == before

    # Payer/controller sees the real reads, availability and default reason.
    assert payer["condition"]["readings"][0]["value"] == pytest.approx(13750.0)
    assert payer["condition"]["readings"][0]["value_status"] == "recorded"
    payer_te = payer["transfer_evidence"]
    assert payer_te["quantity_reads"][0]["quantity"] == pytest.approx(27500.0)
    assert payer_te["quantity_reads"][0]["reads"][0]["value"] == pytest.approx(13750.0)
    assert payer_te["availability"][0]["required"] == pytest.approx(27500.0)
    assert payer_te["availability"][0]["available"] == pytest.approx(13750.0)
    assert payer_te["availability"][0]["ratio"] == pytest.approx(0.5)
    assert payer_te["availability"][0]["reason"] == "insufficient_cash"
    assert payer_te["raw_global_ratio"] == pytest.approx(0.5)
    assert payer_te["fill_ratio"] == pytest.approx(0.0)
    assert payer["default_evidence"]["reason_codes"] == ["insufficient_cash"]
    assert payer["default_evidence"]["reasons"][0]["available"] == pytest.approx(13750.0)
    assert "insufficient_cash" in payer["summary"]
    assert "13750" in _blob(payer)
    assert payer["coverage"].get("redacted") is not True
    assert payer["terms"]["verified"] is True
    assert payer["terms_binding"]["verified"] is True
    assert "digests" not in payer["terms_binding"]  # raw digest stays on the event

    # Counterparty / other contract party: overall outcome, formula and actual
    # payment stay visible; private readings, availability and reasons are
    # withheld with stable structure (no raw values, no reason codes).
    for view in (payee, other):
        assert view["status"] == "ok"
        assert view["condition"]["result"] is True
        assert view["condition"]["evidence_status"] == "recorded"
        assert len(view["condition"]["readings"]) == 1
        assert view["condition"]["readings"][0]["value"] is None
        assert view["condition"]["readings"][0]["value_status"] == "insufficient_permission"
        assert len(view["condition"]["recorded_comparisons"]) == 1
        assert view["condition"]["recorded_comparisons"][0]["left_value"] is None
        assert view["condition"]["recorded_comparisons"][0]["result"] is None
        te = view["transfer_evidence"]
        assert len(te["quantity_reads"]) == 1
        assert te["quantity_reads"][0]["quantity"] is None
        assert te["quantity_reads"][0]["quantity_status"] == "insufficient_permission"
        assert te["quantity_reads"][0]["reads"][0]["value"] is None
        assert te["quantity_reads"][0]["reads"][0]["value_status"] == "insufficient_permission"
        assert len(te["availability"]) == 1
        assert te["availability"][0]["available"] is None
        assert te["availability"][0]["ratio"] is None
        assert te["availability"][0]["required"] is None
        assert te["availability"][0]["reason"] == "insufficient_permission"
        assert te["shortfall_by_from"]["user:payer"]["CASH:CASH"] is None
        assert te["raw_global_ratio"] is None
        assert te["global_ratio"] is None
        # Contract-level outcome and fill ratio stay visible to parties.
        assert te["fill_ratio"] == pytest.approx(0.0)
        assert view["actual"]["state"] == "executed_zero_paid"
        assert view["actual"]["cash_total"] == 0.0
        assert view["claims"]["can_claim_money_arrived"] is False
        assert view["default_evidence"]["present"] is True
        assert view["default_evidence"]["default_occurred"] is True
        assert view["default_evidence"]["reason_codes"] == ["insufficient_permission"]
        assert view["default_evidence"]["reasons"][0]["available"] is None
        assert view["default_evidence"]["reasons"][0]["reason"] == "insufficient_permission"
        assert view["default_evidence"]["shortfall_by_from"]["user:payer"]["CASH:CASH"] is None
        assert view["coverage"]["redacted"] is True
        assert view["coverage"]["complete"] is False
        assert "insufficient_permission" in view["coverage"]["missing"]
        assert any("insufficient_permission" in note for note in view["coverage"]["notes"])
        blob = _blob(view)
        for secret in ("13750", "27500", "insufficient_cash"):
            assert secret not in blob, f"{secret} leaked to non-payer party"
        assert "insufficient_permission" in blob
        # Version binding and completion basis are contract-level facts, not
        # account-private readings, so parties see the same verification result.
        assert view["terms"]["verified"] is True
        assert view["terms_binding"]["status"] == "verified"
        assert view["completion"]["status"] == "verified"

    # Both non-payer parties see the same outcome; payer differs only in the
    # private evidence values (execution/settlement/claims/completion shared).
    for key in ("execution", "settlement", "claims", "completion"):
        assert payer[key] == payee[key], f"{key} should be observer-independent"
        assert payee[key] == other[key], f"{key} should match between non-payer parties"
    for view in (payer, payee, other):
        assert view["actual"]["state"] == "executed_zero_paid"
        assert view["actual"]["cash_total"] == 0.0
        assert view["actual"]["proven_zero"] is True
        assert view["actual"]["legs"] == []
        assert view["actual"]["leg_count"] == 0
        assert view["actual"]["by_asset_type"] == {}
        assert view["actual"]["cash_arrived_by"] == {}
        assert view["actual"]["cash_paid_by"] == {}
    # The payer's formula obligation is proven from the private read; for the
    # other parties it is withheld rather than fabricated (including the group
    # total that used to sit next to the redacted leg quantity).
    assert payer["formula"]["status"] == "known"
    assert payer["formula"]["cash_total"] == pytest.approx(27500.0)
    for view in (payee, other):
        assert view["formula"]["status"] == "unknown"
        assert view["formula"]["cash_total"] is None
        assert view["formula"]["legs"][0]["formula_quantity"] is None
        assert view["formula"]["legs"][0]["group_formula_total"] is None
    assert _blob(payee).count("13750") == 0
    assert _blob(other).count("13750") == 0

    # Non-party: generic denial for both execution and settlement views, and
    # the denial has no target/amount/evidence-existence leak (same as missing).
    denied = explain_contract_execution(cid, observer="user:mallory", rule_id="r_private")
    denied_missing = explain_contract_execution(str(uuid4()), observer="user:mallory", rule_id="r_private")
    assert denied == denied_missing
    assert denied["status"] == "denied"
    denied_settlement = explain_settlement_event(sid, observer="user:mallory")
    denied_settlement_missing = explain_settlement_event(str(uuid4()), observer="user:mallory")
    assert denied_settlement == denied_settlement_missing
    assert denied_settlement["status"] == "denied"
    assert explain_contract(cid, observer="user:mallory")["status"] == "denied"
    denied_blob = _blob(denied) + _blob(denied_settlement) + _blob(explain_contract(cid, observer="user:mallory"))
    for secret in ("13750", "27500", "insufficient_cash", str(sid), cid, raw_payload["terms_digest"]):
        assert secret not in denied_blob

    # Public audience: redacted, no target/amounts/digest.
    public_exec = explain_contract_execution(cid, observer="public", audience="public")
    public_settlement = explain_settlement_event(sid, observer="public", audience="public")
    public_contract = explain_contract(cid, observer="public", audience="public")
    assert public_exec["status"] == "redacted"
    assert public_settlement["status"] == "redacted"
    assert public_contract["status"] == "redacted"
    public_blob = _blob(public_exec) + _blob(public_settlement) + _blob(public_contract)
    for secret in ("13750", "27500", "insufficient_cash", str(sid), cid, raw_payload["terms_digest"]):
        assert secret not in public_blob

    # Raw rule-event payload redaction: the same policy for the new fields.
    redacted_payee = redact_rule_executed_payload(raw_payload, "user:payee", contract_id=cid)
    redacted_compat = redact_rule_executed_payload(raw_payload, None, contract_id=cid)
    for payload in (redacted_payee, redacted_compat):
        assert payload["executed"] is True
        assert payload["condition_evidence"]["result"] is True
        assert payload["condition_evidence"]["reads"][0]["value"] is None
        assert payload["condition_evidence"]["reads"][0]["value_status"] == "insufficient_permission"
        assert payload["transfer_evidence"]["quantity_reads"][0]["quantity"] is None
        assert payload["transfer_evidence"]["availability"][0]["available"] is None
        assert payload["transfer_evidence"]["availability"][0]["reason"] == "insufficient_permission"
        assert payload["transfer_evidence"]["raw_global_ratio"] is None
        assert payload["transfer_evidence"]["fill_ratio"] == pytest.approx(0.0)
        assert payload["transfer_evidence"]["shortfall_by_from"]["user:payer"]["CASH:CASH"] is None
        # Non-secret period/version metadata stays on the event for parties.
        assert payload["runs_before"] == 0 and payload["runs_after"] == 1
        assert payload["completes_contract"] is False
        assert payload["terms_digest"] == raw_payload["terms_digest"]
        assert payload["terms_rules_count"] == 1
        blob = _blob(payload)
        for secret in ("13750", "27500", "insufficient_cash"):
            assert secret not in blob
        # Structure/counts are stable (no side channel through entry counts).
        assert len(payload["condition_evidence"]["reads"]) == len(raw_payload["condition_evidence"]["reads"])
        assert len(payload["condition_evidence"]["comparisons"]) == len(raw_payload["condition_evidence"]["comparisons"])
        assert len(payload["transfer_evidence"]["quantity_reads"]) == len(raw_payload["transfer_evidence"]["quantity_reads"])
        assert len(payload["transfer_evidence"]["availability"]) == len(raw_payload["transfer_evidence"]["availability"])
    # Payer (owner/controller) keeps the real values in the redacted payload.
    redacted_payer = redact_rule_executed_payload(raw_payload, "user:payer", contract_id=cid)
    assert redacted_payer["transfer_evidence"]["quantity_reads"][0]["quantity"] == pytest.approx(27500.0)
    assert redacted_payer["transfer_evidence"]["availability"][0]["available"] == pytest.approx(13750.0)
    assert redacted_payer["condition_evidence"]["reads"][0]["value"] == pytest.approx(13750.0)

    # --- Manual settlement evidence follows the same disclosure policy --------
    env.new_room()
    env.set_time(T0)
    create_account("user:payer", owner_type="user", initial_cash=13750.0)
    create_account("user:payee", owner_type="user", initial_cash=10000.0)
    service = _service()
    cid2 = _manual_contract(
        service,
        transfers=[_transfer("user:payer", "user:payee", 40000.0)],
        parties=["user:payer", "user:payee"],
        required_signers=["user:payer", "user:payee"],
        creator="user:payer",
        default_policy={"params": {"min_fill_ratio": 1.0}},
    )
    service.settle_contract(contract_id=cid2, actor_id="user:payer")
    manual_payload = _settled_events(cid2)[0]["payload"]
    manual_sid = manual_payload["settlement_event_id"]
    m_payer = explain_settlement_event(manual_sid, observer="user:payer")
    m_payee = explain_settlement_event(manual_sid, observer="user:payee")
    assert m_payer["actual"]["state"] == "executed_zero_paid"
    assert m_payer["transfer_evidence"]["availability"][0]["available"] == pytest.approx(13750.0)
    assert m_payer["transfer_evidence"]["availability"][0]["reason"] == "insufficient_cash"
    assert m_payer["default_evidence"]["reason_codes"] == ["insufficient_cash"]
    assert m_payee["transfer_evidence"]["availability"][0]["available"] is None
    assert m_payee["transfer_evidence"]["availability"][0]["reason"] == "insufficient_permission"
    assert m_payee["transfer_evidence"]["availability"][0]["required"] == pytest.approx(40000.0)
    assert m_payee["transfer_evidence"]["fill_ratio"] == pytest.approx(0.0)
    assert m_payee["default_evidence"]["reason_codes"] == ["insufficient_permission"]
    assert m_payee["default_evidence"]["reasons"][0]["available"] is None
    assert m_payee["coverage"]["redacted"] is True
    assert m_payee["completion"]["status"] == "verified"
    assert m_payee["terms"]["verified"] is True
    payee_blob = _blob(m_payee)
    for secret in ("13750", "insufficient_cash"):
        assert secret not in payee_blob
    assert "40000" in payee_blob  # literal obligation from readable terms is not private
    assert explain_settlement_event(manual_sid, observer="user:mallory")["status"] == "denied"
    assert explain_settlement_event(manual_sid, observer="public", audience="public")["status"] == "redacted"
