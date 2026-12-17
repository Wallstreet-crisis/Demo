"""Attestation core (P3/P4): identities, quotes, real fees/bonds, statements, access.

Covers the registry/statement half of design 18 E01:

* default NPC agency and player agency share one registration, pricing, quote,
  case, material, statement, bond and liability interface; no money is created
  (accounts start at zero; fees/deposits/guarantees move real ledger balances);
* client request -> service offer/counter/reject -> client acceptance with
  idempotent retries; real fee escrow/release/refund; bond reservations that
  cannot be double-pledged, with optional degrade-to-opinion;
* structured statements, append-only corrections/withdrawal and ``as_of``
  views where an old view still sees the old version;
* observer-scoped reads: case isolation, private/reviewer/service-only working
  papers, public disclosure without working-paper leakage, generic denial for
  both unauthorised and missing targets;
* restricted contract reference resolution (multi-contract references,
  corrections accepted or pinned, contract-party reads, no side effects).

All tests use isolated real SQLite rooms, the real ledger/event store and the
offline deterministic adapter.  No network, online model or default database.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from attestation_fixture import (  # noqa: E402
    T0,
    env,
    T1,
    T2,
    T2_5,
    T2_10,
    T3,
    T4,
    T5,
    SpyAdapter,
    base_request,
    material,
    open_case,
    offer_and_accept,
)

from ifrontier.infra.sqlite.contracts import get_contract as get_contract_record  # noqa: E402
from ifrontier.infra.sqlite.db import get_connection  # noqa: E402
from ifrontier.infra.sqlite.event_store import SqliteEventStore  # noqa: E402
from ifrontier.services import attestation_reference as reference  # noqa: E402
from ifrontier.services.attestation_registry import (  # noqa: E402
    AttestationConflictError,
    AttestationNotFoundError,
    AttestationStateError,
    AttestationValidationError,
    BondCapacityError,
    GENERIC_NOT_FOUND,
    CONCLUSION_FOUND,
    CONCLUSION_NOT_FOUND,
    CASE_CLOSED,
    CASE_ISSUED,
    CASE_OPEN,
)
from ifrontier.services.contracts import ContractService  # noqa: E402

T1_30 = "2026-12-17T10:30:00+00:00"


# ---------------------------------------------------------------------------
# Services, quotes, real accounts and fees
# ---------------------------------------------------------------------------


def test_default_and_player_agencies_share_interface_and_real_accounts(env):
    env.new_room()
    svc = env.service()
    env.set_time(T1)
    default = svc.get_service("registry:default")
    review = svc.get_service("registry:review")
    assert default["kind"] == "DEFAULT_NPC"
    assert default["status"] == "ACTIVE"
    assert set(default["capabilities"]) == {"PERIODIC", "EXCEPTION", "NO_OBJECTION"}
    assert default["bond"]["bonded_cash"] == 0.0 and default["bond"]["available"] == 0.0
    assert review["kind"] == "DEFAULT_REVIEWER" and review["capabilities"] == ["REVIEW"]
    assert env.cash("registry:default:bond") == 0.0
    assert env.cash("registry:default:operating") == 0.0
    assert env.cash("registry:review:operating") == 0.0

    # A player agency registers through the same interface; accounts start at 0.
    reg = svc.register_service(
        operator_id="user:alice",
        display_name="Alice 调查社",
        pricing={"one_time_fee": 250.0, "currency": "CASH"},
        liability_limit=20_000.0,
    )
    sid = reg["service"]["service_id"]
    assert sid == "agency:alice" and reg["service"]["kind"] == "PLAYER"
    assert env.cash("agency:alice:bond") == 0.0 and env.cash("agency:alice:operating") == 0.0
    again = svc.register_service(operator_id="user:alice", display_name="ignored")
    assert again["idempotent"] is True and again["service"]["service_id"] == sid
    with pytest.raises(AttestationConflictError):
        svc.register_service(operator_id="user:mallory", service_id=sid)
    with pytest.raises(AttestationValidationError):
        svc.register_service(operator_id="user:mallory", service_id="registry:fake")

    # Real funding from existing test accounts (no value is created by the service).
    env.fund("agency:alice:bond", 20_000.0)

    # Client requests a guarantee-backed engagement from the player agency;
    # pricing comes from the agency's public price list.
    request = base_request(mode="NO_OBJECTION", guarantee_limit=5_000.0, challenge_window_seconds=60)
    request.pop("fee")
    quote = svc.request_quote(
        actor_id="user:client", service_id=sid, request=request, request_key="order-player-1", now=T1
    )
    assert quote["status"] == "REQUESTED"
    assert quote["quote"]["policy"]["challenge"]["deposit"] == 0.0
    offered = svc.respond_to_request(
        quote_id=quote["quote_id"], actor_id="user:alice", decision="ACCEPT", now=T1
    )
    assert offered["status"] == "OFFERED"
    assert offered["quote"]["terms"]["fee"] == 250.0
    assert offered["quote"]["terms"]["guarantee_limit"] == 5_000.0
    accepted = svc.accept_quote(quote_id=quote["quote_id"], actor_id="user:client", now=T1)
    assert accepted["status"] == CASE_OPEN
    case = accepted["case"]
    assert case["service_id"] == sid and case["client_id"] == "user:client"
    assert case["fee"] == 250.0 and case["fee_status"] == "ESCROWED"
    assert case["guarantee_limit"] == 5_000.0 and case["guarantee_reserved"] == 5_000.0
    # Fee left the client; bond was pledged but not spent; no money was created.
    assert env.cash("user:client") == 100_000.0 - 250.0
    assert env.cash("agency:alice:operating") == 0.0
    assert env.cash("agency:alice:bond") == 20_000.0
    profile = svc.get_service(sid)
    assert profile["bond"]["reserved"] == 5_000.0
    assert profile["bond"]["available"] == 15_000.0
    assert env.cash(case["escrow_account"]) == 250.0

    # The default NPC agency works through the exact same flow with its default price (0).
    req2 = base_request(mode="NO_OBJECTION", challenge_window_seconds=60)
    qid2, case2 = offer_and_accept(
        svc, request=req2, request_key="order-default-1", now=T1
    )
    default_case = svc.get_case("user:client", case2)
    assert default_case["service_id"] == "registry:default"
    assert default_case["fee"] == 0.0 and default_case["fee_status"] == "NONE"
    assert env.cash("user:client") == 100_000.0 - 250.0
    assert env.cash("registry:default:operating") == 0.0


def test_quote_idempotency_state_machine_and_expiry(env):
    env.new_room()
    svc = env.service()
    env.set_time(T1)
    request = base_request(mode="NO_OBJECTION", challenge_window_seconds=60)
    q1 = svc.request_quote(
        actor_id="user:client", service_id="registry:default", request=request, request_key="order-1", now=T1
    )
    q2 = svc.request_quote(
        actor_id="user:client", service_id="registry:default", request=request, request_key="order-1", now=T1
    )
    assert q2["idempotent"] is True and q2["quote_id"] == q1["quote_id"]
    with pytest.raises(AttestationConflictError):
        changed = dict(request)
        changed["proposition_text"] = "a different proposition under the same key"
        svc.request_quote(
            actor_id="user:client", service_id="registry:default", request=changed, request_key="order-1", now=T1
        )

    # Client cannot accept before the service has offered; wrong actors are denied generically.
    with pytest.raises(AttestationStateError):
        svc.accept_quote(quote_id=q1["quote_id"], actor_id="user:client", now=T1)
    with pytest.raises(AttestationNotFoundError) as bad_actor:
        svc.respond_to_request(quote_id=q1["quote_id"], actor_id="user:mallory", decision="ACCEPT", now=T1)
    assert str(bad_actor.value) == GENERIC_NOT_FOUND
    with pytest.raises(AttestationNotFoundError):
        svc.accept_quote(quote_id=q1["quote_id"], actor_id="user:other_client", now=T1)
    with pytest.raises(AttestationNotFoundError):
        svc.get_quote(observer_id="user:other_client", quote_id=q1["quote_id"])

    offered = svc.respond_to_request(
        quote_id=q1["quote_id"], actor_id="registry:default", decision="ACCEPT", now=T1
    )
    assert offered["status"] == "OFFERED"
    assert offered["quote"]["expires_at"] == T2  # T1 + 3600s offer ttl
    assert svc.respond_to_request(
        quote_id=q1["quote_id"], actor_id="registry:default", decision="ACCEPT", now=T1
    )["idempotent"] is True
    accepted = svc.accept_quote(quote_id=q1["quote_id"], actor_id="user:client", now=T1)
    again = svc.accept_quote(quote_id=q1["quote_id"], actor_id="user:client", now=T1)
    assert again["idempotent"] is True and again["case_id"] == accepted["case_id"]
    assert len(svc.list_cases("user:client")) == 1
    assert len(svc.list_quotes(observer_id="user:client")) == 1

    # Rejection is final and idempotent; the client cannot accept a rejected quote.
    reject_req = base_request(mode="NO_OBJECTION", challenge_window_seconds=60)
    qr = svc.request_quote(
        actor_id="user:client", service_id="registry:default", request=reject_req, request_key="order-reject", now=T1
    )
    rejected = svc.respond_to_request(
        quote_id=qr["quote_id"], actor_id="registry:default", decision="REJECT", note="outside scope", now=T1
    )
    assert rejected["status"] == "REJECTED"
    assert rejected["quote"]["status_reason"] == "outside scope"
    assert svc.respond_to_request(
        quote_id=qr["quote_id"], actor_id="registry:default", decision="REJECT", now=T1
    )["idempotent"] is True
    with pytest.raises(AttestationStateError):
        svc.accept_quote(quote_id=qr["quote_id"], actor_id="user:client", now=T1)

    # Expired offer: acceptance after the offer TTL is refused and the quote is marked EXPIRED.
    expire_req = base_request(mode="NO_OBJECTION", challenge_window_seconds=60)
    qe = svc.request_quote(
        actor_id="user:client", service_id="registry:default", request=expire_req, request_key="order-expire", now=T1
    )
    svc.respond_to_request(quote_id=qe["quote_id"], actor_id="registry:default", decision="ACCEPT", now=T1)
    with pytest.raises(AttestationStateError):
        svc.accept_quote(quote_id=qe["quote_id"], actor_id="user:client", now=T2_10)
    assert svc.get_quote(observer_id="user:client", quote_id=qe["quote_id"])["status"] == "EXPIRED"


def test_fee_escrow_release_refund_and_retry_idempotency(env):
    env.new_room()
    svc = env.service()
    env.set_time(T1)
    svc.update_service(
        service_id="registry:default", operator_id="registry:default", pricing={"one_time_fee": 100.0}
    )
    request = base_request(
        mode="NO_OBJECTION", challenge_window_seconds=60, responsibility_period_seconds=0
    )
    request.pop("fee")  # use the service price list
    qid, case_id = offer_and_accept(svc, request=request, request_key="fee-case-1", now=T1)
    assert env.cash("user:client") == 99_900.0
    case = svc.get_case("user:client", case_id)
    assert case["fee"] == 100.0 and case["fee_status"] == "ESCROWED"
    assert env.cash(case["escrow_account"]) == 100.0
    assert env.cash("registry:default:operating") == 0.0
    ledger_count = get_connection().execute("SELECT COUNT(*) AS n FROM ledger_entries").fetchone()["n"]

    # Accepting / offering / ticking before the deadline never repeats a charge or call.
    svc.accept_quote(quote_id=qid, actor_id="user:client", now=T1)
    svc.tick(now=T1)
    svc.tick(now=T2)
    assert svc.adapter_call_count() == 0
    assert get_connection().execute("SELECT COUNT(*) AS n FROM ledger_entries").fetchone()["n"] == ledger_count

    # Deadline is T2 + 60s = 11:01; at 11:05 the default pass is issued and the case closes.
    report = svc.tick(now=T2_5)
    assert len(report["no_objection_passes"]) == 1
    assert report["adapter_calls"] == 0
    assert report["cases_closed"] and report["cases_closed"][0]["case_id"] == case_id
    assert env.cash("user:client") == 99_900.0
    assert env.cash("registry:default:operating") == 100.0
    assert env.cash(case["escrow_account"]) == 0.0
    assert env.cash("registry:default:bond") == 0.0
    env.set_time(T2_5)
    closed = svc.get_case("user:client", case_id, as_of=T2_5)
    assert closed["status"] == CASE_CLOSED and closed["fee_status"] == "RELEASED"
    claim = closed["claims"][0]
    assert claim["conclusion"] == "DEFAULT_PASS" and claim["investigated"] is False
    # Repeated tick is a no-op: no new statement, payment or adapter call.
    ledger_after = get_connection().execute("SELECT COUNT(*) AS n FROM ledger_entries").fetchone()["n"]
    again = svc.tick(now=T2_5)
    assert again["no_objection_passes"] == [] and again["cases_closed"] == []
    assert again["adapter_calls"] == 0
    assert get_connection().execute("SELECT COUNT(*) AS n FROM ledger_entries").fetchone()["n"] == ledger_after
    assert env.cash("registry:default:operating") == 100.0

    # Second case: service exits before the deadline -> INCOMPLETE record (not a
    # default pass, no adapter call); the escrowed fee is refunded at close.
    request2 = dict(request)
    request2["object_ref"] = "contract:demo-2"
    qid2, case2 = offer_and_accept(svc, request=request2, request_key="fee-case-2", now=T1)
    assert env.cash("user:client") == 99_800.0
    svc.complete_exit(service_id="registry:default", operator_id="registry:default", note="withdrawn", now=T1)
    report2 = svc.tick(now=T2_5)
    assert report2["adapter_calls"] == 0
    incomplete = [c for c in report2["incomplete_records"] if c["case_id"] == case2]
    assert len(incomplete) == 1
    case2_view = svc.get_case("user:client", case2, as_of=T2_5)
    assert case2_view["status"] == CASE_CLOSED
    assert case2_view["fee_status"] == "REFUNDED"
    assert case2_view["claims"][0]["conclusion"] == "INCOMPLETE"
    assert case2_view["claims"][0]["investigated"] is False
    assert env.cash("user:client") == 99_900.0
    assert env.cash("registry:default:operating") == 100.0
    assert env.cash(case2_view["escrow_account"]) == 0.0


def test_guarantee_capacity_no_double_pledge_and_optional_degrade(env):
    env.new_room()
    svc = env.service()
    env.set_time(T1)
    env.fund("registry:default:bond", 15_000.0)

    req1 = base_request(mode="NO_OBJECTION", guarantee_limit=10_000.0, challenge_window_seconds=60)
    _q1, case1 = offer_and_accept(svc, request=req1, request_key="bond-1", now=T1)
    profile = svc.get_service("registry:default")
    assert profile["bond"]["bonded_cash"] == 15_000.0
    assert profile["bond"]["reserved"] == 10_000.0 and profile["bond"]["available"] == 5_000.0
    assert env.cash("registry:default:bond") == 15_000.0  # pledged, not spent

    # Same bond cannot be pledged for a second full guarantee.
    req2 = base_request(mode="NO_OBJECTION", guarantee_limit=10_000.0, challenge_window_seconds=60)
    q2 = svc.request_quote(
        actor_id="user:client", service_id="registry:default", request=req2, request_key="bond-2", now=T1
    )
    with pytest.raises(BondCapacityError):
        svc.respond_to_request(
            quote_id=q2["quote_id"], actor_id="registry:default", decision="ACCEPT", now=T1
        )
    assert svc.get_quote(observer_id="user:client", quote_id=q2["quote_id"])["status"] == "REQUESTED"

    # With allow_degrade_guarantee the offer is degraded to the real available capacity.
    req3 = base_request(
        mode="NO_OBJECTION",
        guarantee_limit=10_000.0,
        challenge_window_seconds=60,
        allow_degrade_guarantee=True,
    )
    q3 = svc.request_quote(
        actor_id="user:client", service_id="registry:default", request=req3, request_key="bond-3", now=T1
    )
    offer3 = svc.respond_to_request(
        quote_id=q3["quote_id"], actor_id="registry:default", decision="ACCEPT", now=T1
    )
    assert offer3["degraded"] is True
    assert offer3["quote"]["terms"]["guarantee_limit"] == 5_000.0
    assert offer3["quote"]["pricing"]["degraded_from"] == 10_000.0
    acc3 = svc.accept_quote(quote_id=q3["quote_id"], actor_id="user:client", now=T1)
    case3 = acc3["case"]
    assert case3["guarantee_limit"] == 5_000.0 and case3["guarantee_reserved"] == 5_000.0
    profile = svc.get_service("registry:default")
    assert profile["bond"]["reserved"] == 15_000.0 and profile["bond"]["available"] == 0.0

    # No capacity left: a degraded guarantee becomes an opinion-only engagement (0 pledge).
    req4 = base_request(
        mode="NO_OBJECTION", guarantee_limit=1_000.0, challenge_window_seconds=60, allow_degrade_guarantee=True
    )
    q4 = svc.request_quote(
        actor_id="user:client", service_id="registry:default", request=req4, request_key="bond-4", now=T1
    )
    offer4 = svc.respond_to_request(
        quote_id=q4["quote_id"], actor_id="registry:default", decision="ACCEPT", now=T1
    )
    assert offer4["degraded"] is True and offer4["quote"]["terms"]["guarantee_limit"] == 0.0
    acc4 = svc.accept_quote(quote_id=q4["quote_id"], actor_id="user:client", now=T1)
    assert acc4["case"]["guarantee_limit"] == 0.0 and acc4["case"]["guarantee_reserved"] == 0.0

    # A liability policy that exceeds the guarantee is rejected at request time.
    bad = base_request(
        mode="NO_OBJECTION",
        guarantee_limit=5_000.0,
        challenge_window_seconds=60,
        challenge_policy={
            "deposit": 0.0,
            "on_overturn": {"payout_amount": 6_000.0, "payout_to": "CHALLENGER"},
        },
    )
    with pytest.raises(AttestationValidationError):
        svc.request_quote(
            actor_id="user:client", service_id="registry:default", request=bad, request_key="bond-bad", now=T1
        )

    # Unfunded default agency cannot sell a guarantee at all: no value is conjured.
    env.new_room()
    svc2 = env.service()
    env.set_time(T1)
    req5 = base_request(mode="NO_OBJECTION", guarantee_limit=1_000.0, challenge_window_seconds=60)
    q5 = svc2.request_quote(
        actor_id="user:client", service_id="registry:default", request=req5, request_key="bond-unfunded", now=T1
    )
    with pytest.raises(BondCapacityError):
        svc2.respond_to_request(quote_id=q5["quote_id"], actor_id="registry:default", decision="ACCEPT", now=T1)


# ---------------------------------------------------------------------------
# Statements: corrections, as_of views, withdrawal
# ---------------------------------------------------------------------------


def test_statement_correction_versions_and_as_of_views(env):
    env.new_room()
    svc = env.service()
    env.set_time(T1)
    request = base_request(mode="EXCEPTION", challenge_window_seconds=600, fee=0.0)
    case_id = open_case(svc, request=request, request_key="version-1", now=T1)
    submitted = svc.submit_material(
        case_id=case_id,
        actor_id="user:client",
        title="payment records",
        text="consulting invoice",
        content={"signals": ["violation"], "trigger": True},
        request_key="mat-1",
        now=T1,
    )
    material_id = submitted["material_id"]
    report = svc.tick(now=T1_30)
    assert report["adapter_calls"] == 1
    claim_old = report["exception_reports"][0]["claim_id"]
    old_view = svc.get_claim("user:client", claim_old, as_of=T1_30)
    assert old_view["conclusion"] == CONCLUSION_FOUND
    assert old_view["validity_status"] == "ACTIVE" and old_view["version"] == 1
    assert old_view["evidence_refs"] == [material_id]
    assert svc.get_case("user:client", case_id)["status"] == CASE_ISSUED
    payments_before = svc.list_payments(observer_id="user:client", case_id=case_id)
    ledger_before = get_connection().execute("SELECT COUNT(*) AS n FROM ledger_entries").fetchone()["n"]
    adapter_calls_before = svc.adapter_call_count()

    # C proactively corrects the statement: a new version is appended, nothing is deleted.
    correction = svc.correct_statement(
        case_id=case_id,
        actor_id="registry:default",
        new_conclusion=CONCLUSION_NOT_FOUND,
        reason="the invoice was for unrelated consulting and falls outside the positive examples",
        evidence_refs=[material_id],
        request_key="correct-1",
        now=T3,
    )
    claim_new = correction["claim_id"]
    assert correction["version"] == 2 and correction["supersedes_claim_id"] == claim_old
    new_view = svc.get_claim("user:client", claim_new, as_of=T3)
    assert new_view["conclusion"] == CONCLUSION_NOT_FOUND
    assert new_view["statement_kind"] == "CORRECTION" and new_view["version"] == 2
    assert new_view["supersedes_claim_id"] == claim_old and new_view["corrects_claim_id"] == claim_old
    assert new_view["observation_start"] == old_view["observation_start"]
    assert new_view["observation_end"] == old_view["observation_end"]
    assert new_view["issued_at"] == T3

    # Old as_of view: old version is still ACTIVE and the new version is invisible.
    old_again = svc.get_claim("user:client", claim_old, as_of=T1_30)
    assert old_again["validity_status"] == "ACTIVE"
    assert old_again["conclusion"] == CONCLUSION_FOUND
    claims_old_time = svc.list_claims("user:client", case_id, as_of=T1_30)
    assert [c["claim_id"] for c in claims_old_time] == [claim_old]
    case_old_time = svc.get_case("user:client", case_id, as_of=T1_30)
    assert [c["claim_id"] for c in case_old_time["claims"]] == [claim_old]
    assert case_old_time["current_claims"][old_view["root_claim_id"]] == claim_old

    # New as_of view: old is SUPERSEDED, new is ACTIVE, both remain on record.
    old_at_new = svc.get_claim("user:client", claim_old, as_of=T3)
    assert old_at_new["validity_status"] == "SUPERSEDED"
    assert old_at_new["conclusion"] == CONCLUSION_FOUND
    assert old_at_new["superseded_by_claim_id"] == claim_new and old_at_new["superseded_at"] == T3
    assert old_at_new["issued_at"] == T1_30  # original issue time preserved
    claims_new_time = svc.list_claims("user:client", case_id, as_of=T3)
    by_id = {c["claim_id"]: c for c in claims_new_time}
    assert by_id[claim_old]["validity_status"] == "SUPERSEDED"
    assert by_id[claim_new]["validity_status"] == "ACTIVE"
    case_new_time = svc.get_case("user:client", case_id, as_of=T3)
    assert case_new_time["current_claims"][old_view["root_claim_id"]] == claim_new
    # Row is retained, not deleted.
    stored_old = svc.get_claim("user:client", claim_old, as_of=T1_30)
    assert stored_old["claim_id"] == claim_old

    # Retry of the correction is idempotent; different content under the same key conflicts.
    retry = svc.correct_statement(
        case_id=case_id,
        actor_id="registry:default",
        new_conclusion=CONCLUSION_NOT_FOUND,
        reason="the invoice was for unrelated consulting and falls outside the positive examples",
        evidence_refs=[material_id],
        request_key="correct-1",
        now=T3,
    )
    assert retry["idempotent"] is True and retry["claim_id"] == claim_new
    with pytest.raises(AttestationConflictError):
        svc.correct_statement(
            case_id=case_id,
            actor_id="registry:default",
            new_conclusion=CONCLUSION_FOUND,
            reason="different content",
            request_key="correct-1",
            now=T3,
        )
    # One active chain tip only; total versions = 2.
    assert len(svc.list_claims("user:client", case_id, as_of=T3)) == 2

    # No old money was reversed and no adapter was called by corrections/reads.
    assert svc.list_payments(observer_id="user:client", case_id=case_id) == payments_before
    assert get_connection().execute("SELECT COUNT(*) AS n FROM ledger_entries").fetchone()["n"] == ledger_before
    assert svc.adapter_call_count() == adapter_calls_before

    # Withdrawal is append-only as well: old as_of still sees ACTIVE, new as_of sees WITHDRAWN.
    withdrawn = svc.withdraw_statement(
        claim_id=claim_new, actor_id="registry:default", reason="issued in error", now=T4
    )
    assert withdrawn["validity_status"] == "WITHDRAWN"
    assert svc.get_claim("user:client", claim_new, as_of=T3)["validity_status"] == "ACTIVE"
    after_withdraw = svc.get_claim("user:client", claim_new, as_of=T4)
    assert after_withdraw["validity_status"] == "WITHDRAWN" and after_withdraw["withdrawn_at"] == T4
    assert svc.get_claim("user:client", claim_old, as_of=T4)["validity_status"] == "SUPERSEDED"
    assert svc.withdraw_statement(
        claim_id=claim_new, actor_id="registry:default", reason="retry", now=T4
    )["idempotent"] is True


# ---------------------------------------------------------------------------
# Access boundaries, private working papers, public disclosure
# ---------------------------------------------------------------------------


def _exception_case_with_mixed_materials(env, svc):
    request = base_request(
        mode="EXCEPTION",
        fee=0.0,
        challenge_window_seconds=600,
        authorized_readers=["user:reader"],
    )
    case_id = open_case(svc, request=request, request_key="access-1", now=T1)
    m_private = svc.submit_material(
        case_id=case_id, actor_id="user:client", title="client private notes", text="privileged",
        content={"signals": ["violation"], "trigger": False}, visibility="PRIVATE",
        request_key="acc-m-private", now=T1,
    )["material_id"]
    m_service = svc.submit_material(
        case_id=case_id, actor_id="registry:default", title="agency internal memo", text="internal",
        content={"trigger": False}, visibility="SERVICE_ONLY", request_key="acc-m-service", now=T1,
    )["material_id"]
    m_reviewer = svc.submit_material(
        case_id=case_id, actor_id="user:client", title="for reviewer only", text="eyes only",
        content={"signals": ["compliant"], "trigger": False}, visibility="REVIEWER_ONLY",
        request_key="acc-m-reviewer", now=T1,
    )["material_id"]
    m_party = svc.submit_material(
        case_id=case_id, actor_id="user:client", title="shared evidence", text="invoice",
        content={"signals": ["violation"], "trigger": True}, visibility="CASE_PARTIES",
        request_key="acc-m-party", now=T1,
    )["material_id"]
    return case_id, {"private": m_private, "service": m_service, "reviewer": m_reviewer, "party": m_party}


def test_working_paper_visibility_and_service_reader_scope(env):
    env.new_room()
    spy = SpyAdapter()
    svc = env.service(adapters={"offline:deterministic": spy})
    env.set_time(T1)
    case_id, mids = _exception_case_with_mixed_materials(env, svc)
    report = svc.tick(now=T1_30)
    assert report["adapter_calls"] == 1, report
    env.set_time(T1_30)
    # The issuing service only saw CASE_PARTIES + SERVICE_ONLY material; PRIVATE and
    # REVIEWER_ONLY working papers never entered the adapter input.
    assert len(spy.calls) == 1
    seen_ids = {m["material_id"] for m in spy.calls[0]["materials"]}
    assert seen_ids == {mids["party"], mids["service"]}
    assert "client private notes" not in str(spy.calls[0])
    claim_id = report["exception_reports"][0]["claim_id"]
    claim = svc.get_claim("user:client", claim_id)
    assert claim["conclusion"] == CONCLUSION_FOUND
    assert claim["evidence_refs"] == [mids["party"]]

    # Material reads: submitter, explicit readers and visibility scope only.
    assert svc.get_material("user:client", mids["private"])["title"] == "client private notes"
    for observer in ("registry:default", "user:subject", "registry:review", "user:reader", "user:mallory"):
        with pytest.raises(AttestationNotFoundError) as exc:
            svc.get_material(observer, mids["private"])
        assert str(exc.value) == GENERIC_NOT_FOUND
    assert svc.get_material("registry:default", mids["service"])["title"] == "agency internal memo"
    with pytest.raises(AttestationNotFoundError):
        svc.get_material("user:client", mids["service"])  # SERVICE_ONLY, client is not the submitter
    assert svc.get_material("registry:review", mids["reviewer"])["title"] == "for reviewer only"
    assert svc.get_material("user:client", mids["reviewer"])["title"] == "for reviewer only"  # submitter
    with pytest.raises(AttestationNotFoundError):
        svc.get_material("registry:default", mids["reviewer"])
    for observer in ("user:client", "user:subject", "registry:default", "registry:review", "user:reader"):
        assert svc.get_material(observer, mids["party"])["material_id"] == mids["party"]
    for observer in ("user:mallory", "user:other_client", "public"):
        with pytest.raises(AttestationNotFoundError):
            svc.get_material(observer, mids["party"])

    # Missing and unauthorised material ids produce the exact same generic error.
    with pytest.raises(AttestationNotFoundError) as missing:
        svc.get_material("user:mallory", "does-not-exist")
    with pytest.raises(AttestationNotFoundError) as denied:
        svc.get_material("user:mallory", mids["party"])
    assert str(missing.value) == str(denied.value) == GENERIC_NOT_FOUND

    # Case enumeration is observer-scoped; no existence leak through lists.
    assert [c["case_id"] for c in svc.list_cases("user:client")] == [case_id]
    assert svc.list_cases("user:other_client") == []
    assert svc.list_cases("user:mallory") == []
    for observer in ("user:client", "user:subject", "registry:default", "registry:review", "user:reader"):
        case_view = svc.get_case(observer, case_id)
        assert case_view["case_id"] == case_id
    for observer in ("user:mallory", "user:other_client", "public"):
        with pytest.raises(AttestationNotFoundError):
            svc.get_case(observer, case_id)
        with pytest.raises(AttestationNotFoundError):
            svc.list_claims(observer, case_id)
        with pytest.raises(AttestationNotFoundError):
            svc.list_materials(observer, case_id)
        with pytest.raises(AttestationNotFoundError):
            svc.get_claim(observer, claim_id)

    # get_case material metadata follows the same per-material visibility.
    client_case = svc.get_case("user:client", case_id)
    assert {m["material_id"] for m in client_case["materials"]} == {mids["private"], mids["reviewer"], mids["party"]}
    agency_case = svc.get_case("registry:default", case_id)
    assert {m["material_id"] for m in agency_case["materials"]} == {mids["service"], mids["party"]}
    reader_case = svc.get_case("user:reader", case_id)
    assert {m["material_id"] for m in reader_case["materials"]} == {mids["party"]}

    # Public disclosure: explicit client authorisation; public projection never
    # contains working-paper ids/contents; before disclosure the public cannot read.
    with pytest.raises(AttestationNotFoundError):
        svc.get_claim("public", claim_id)
    with pytest.raises(AttestationNotFoundError):
        svc.disclose_statement(claim_id=claim_id, actor_id="user:mallory", now=T2_10)
    disclosed = svc.disclose_statement(claim_id=claim_id, actor_id="user:client", now=T2_10)
    assert disclosed["visibility"] == "PUBLIC" and disclosed["disclosed_at"] == T2_10
    public_view = svc.get_claim("public", claim_id, as_of=T2_10)
    assert public_view["conclusion"] == CONCLUSION_FOUND
    assert "evidence_refs" not in public_view and "authorized_readers" not in public_view
    assert mids["party"] not in str(public_view)
    assert "client private notes" not in str(public_view)
    with pytest.raises(AttestationNotFoundError):
        svc.get_claim("public", claim_id, as_of=T1_30)  # before disclosure
    # Case readers still see the internal projection with evidence refs.
    assert svc.get_claim("user:client", claim_id, as_of=T2_10)["evidence_refs"] == [mids["party"]]
    assert svc.disclose_statement(claim_id=claim_id, actor_id="user:client", now=T2_10)["idempotent"] is True


# ---------------------------------------------------------------------------
# Contract reference resolution (read-only; multiple contracts; corrections)
# ---------------------------------------------------------------------------


def _make_contract(
    terms: dict,
    parties=("user:client", "user:buyer"),
    title="attestation-linked contract",
    actor_id="user:client",
):
    service = ContractService(SqliteEventStore())
    return service.create_contract(
        kind="SERVICE",
        title=title,
        terms=terms,
        parties=list(parties),
        required_signers=list(parties),
        actor_id=actor_id,
    )


def test_contract_reference_resolution_multi_contract_and_corrections(env):
    env.new_room()
    svc = env.service()
    env.set_time(T1)
    request = base_request(mode="EXCEPTION", fee=0.0, challenge_window_seconds=600)
    case_id = open_case(svc, request=request, request_key="ref-case", now=T1)
    svc.submit_material(
        case_id=case_id, actor_id="user:client", title="evidence", text="invoice",
        content={"signals": ["violation"], "trigger": True}, request_key="ref-m1", now=T1,
    )
    report = svc.tick(now=T1_30)
    claim_id = report["exception_reports"][0]["claim_id"]
    claim = svc.get_claim("user:client", claim_id, as_of=T1_30)
    window_start, window_end = claim["observation_start"], claim["observation_end"]
    assert window_start == T1 and window_end == T1_30

    pinned = {
        "case_id": case_id,
        "claim_id": claim_id,
        "observation_start": window_start,
        "observation_end": window_end,
        "protocol_version": "attest-v1",
        "accept_corrections": False,
        "accepted_conclusions": ["FOUND"],
    }
    follow_whitelist = dict(pinned, accept_corrections=True)
    follow_any = dict(pinned, accept_corrections=True)
    follow_any.pop("accepted_conclusions")
    contract_pinned = _make_contract({"attestation_bindings": [pinned]}, title="pinned source")
    contract_follow_whitelist = _make_contract(
        {"attestation_bindings": [follow_whitelist]}, title="accepts corrections, FOUND only"
    )
    contract_follow_any = _make_contract({"attestation_bindings": [follow_any]}, title="accepts corrections")
    # Another contract that only names a different binding; the pinned binding is not in its terms.
    other_binding = dict(pinned, accepted_conclusions=["NOT_FOUND"])
    contract_other = _make_contract({"attestation_bindings": [other_binding]}, title="other terms")
    assert get_contract_record(contract_pinned).parties == ["user:client", "user:buyer"]
    assert reference.extract_contract_bindings({"attestation_bindings": [pinned]})[0]["case_id"] == case_id

    # Candidate discovery for contract drafting (as of the issue time).
    candidates = reference.binding_candidates(case_id, as_of=T1_30, observer_id="user:client")
    assert len(candidates["candidates"]) == 1
    cand = candidates["candidates"][0]
    assert cand["claim_id"] == claim_id and cand["conclusion"] == "FOUND"
    assert cand["binding"]["claim_id"] == claim_id
    assert reference.candidate_binding(claim_id)["accept_corrections"] is False
    with pytest.raises(AttestationNotFoundError):
        reference.binding_candidates(case_id, as_of=T1_30, observer_id="user:mallory")

    # A contract party may read the statement it relies on (restricted projection);
    # an outsider cannot, and the restriction matches the non-party claim read.
    via_contract = svc.get_claim("user:buyer", claim_id, contract_id=contract_pinned, as_of=T1_30)
    assert via_contract["conclusion"] == CONCLUSION_FOUND
    assert "evidence_refs" not in via_contract
    with pytest.raises(AttestationNotFoundError):
        svc.get_claim("user:mallory", claim_id, contract_id=contract_pinned, as_of=T1_30)
    with pytest.raises(AttestationNotFoundError):
        svc.get_claim("user:b", claim_id, as_of=T1_30)  # third party not yet authorised

    # Future / not-yet-issued: nothing is readable before issued_at.
    before = reference.resolve_binding(pinned, as_of=T1, observer_id="user:client")
    assert before["resolved"] is False and before["status"] == "NOT_YET_ISSUED"
    assert before["claim_id"] is None and before["conclusion"] is None and before["readable"] is False

    adapter_calls_before = svc.adapter_call_count()
    events_before = get_connection().execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"]
    ledger_before = get_connection().execute("SELECT COUNT(*) AS n FROM ledger_entries").fetchone()["n"]

    res_pinned = reference.resolve_contract_reference("user:client", contract_pinned, pinned, as_of=T3)
    res_whitelist = reference.resolve_contract_reference("user:buyer", contract_follow_whitelist, follow_whitelist, as_of=T3)
    res_any = reference.resolve_contract_reference("user:client", contract_follow_any, follow_any, as_of=T3)
    for res in (res_pinned, res_whitelist, res_any):
        assert res["resolved"] is True and res["accepted"] is True
        assert res["conclusion"] == CONCLUSION_FOUND and res["claim_id"] == claim_id
        assert res["view_mode"] == "contract"
        assert "evidence_refs" not in res["statement"]
    # The same issued statement can be referenced by several contracts; reading has no side effects.
    assert svc.adapter_call_count() == adapter_calls_before
    assert get_connection().execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"] == events_before
    assert get_connection().execute("SELECT COUNT(*) AS n FROM ledger_entries").fetchone()["n"] == ledger_before

    # Unauthorised readers / bindings not in the contract's terms get generic denial.
    denied = reference.resolve_contract_reference("user:mallory", contract_pinned, pinned, as_of=T3)
    assert denied["status"] == "NOT_ACCESSIBLE" and denied["generic"] is True and denied["conclusion"] is None
    denied_missing = reference.resolve_contract_reference("user:mallory", "no-such-contract", pinned, as_of=T3)
    assert denied_missing == denied
    not_listed = reference.resolve_contract_reference("user:client", contract_other, pinned, as_of=T3)
    assert not_listed["status"] == "NOT_ACCESSIBLE" and not_listed["generic"] is True
    # A client who is not a party to this contract cannot read via it either.
    other_contract = _make_contract(
        {"attestation_bindings": [pinned]}, parties=("user:b", "user:buyer"), actor_id="user:b"
    )
    assert reference.resolve_contract_reference("user:client", other_contract, pinned, as_of=T3)["generic"] is True

    # C corrects the statement at T4.
    correction = svc.correct_statement(
        case_id=case_id, actor_id="registry:default", new_conclusion=CONCLUSION_NOT_FOUND,
        reason="replacement evidence changes the conclusion", request_key="ref-corr-1", now=T4,
    )
    new_claim_id = correction["claim_id"]

    # Pinned contract (accept_corrections=False): still the old version, still accepted,
    # now reported as SUPERSEDED by the as-of view.
    pinned_after = reference.resolve_contract_reference("user:client", contract_pinned, pinned, as_of=T4)
    assert pinned_after["accepted"] is True and pinned_after["claim_id"] == claim_id
    assert pinned_after["conclusion"] == CONCLUSION_FOUND
    assert pinned_after["validity_status"] == "SUPERSEDED" and pinned_after["followed_corrections"] is False
    # Old as_of view of the following contract still sees the old version.
    follow_before = reference.resolve_contract_reference(
        "user:client", contract_follow_any, follow_any, as_of=T3
    )
    assert follow_before["claim_id"] == claim_id and follow_before["conclusion"] == CONCLUSION_FOUND
    # Following contract sees the correction, which fails the FOUND-only whitelist.
    follow_after = reference.resolve_contract_reference(
        "user:client", contract_follow_whitelist, follow_whitelist, as_of=T4
    )
    assert follow_after["resolved"] is True and follow_after["accepted"] is False
    assert follow_after["claim_id"] == new_claim_id and follow_after["conclusion"] == CONCLUSION_NOT_FOUND
    assert follow_after["followed_corrections"] is True and follow_after["reason"] == "conclusion_not_accepted"
    assert [c["claim_id"] for c in follow_after["chain"]] == [claim_id, new_claim_id]
    assert follow_after["chain"][0]["validity_status"] == "SUPERSEDED"
    # Without a conclusion whitelist the following contract accepts the corrected version.
    follow_any_after = reference.resolve_contract_reference(
        "user:buyer", contract_follow_any, follow_any, as_of=T4
    )
    assert follow_any_after["accepted"] is True and follow_any_after["claim_id"] == new_claim_id

    # Candidate discovery after the correction exposes the new chain tip, not the old leaf.
    tips = reference.binding_candidates(case_id, as_of=T4, observer_id="user:client")["candidates"]
    assert len(tips) == 1 and tips[0]["claim_id"] == new_claim_id and tips[0]["conclusion"] == "NOT_FOUND"

    # WITHDRAWN statement: pinned old version is unaffected, the correction chain tip is not accepted.
    svc.withdraw_statement(claim_id=new_claim_id, actor_id="registry:default", reason="withdrawn", now=T5)
    withdrawn = reference.resolve_contract_reference(
        "user:client", contract_follow_any, follow_any, as_of=T5
    )
    assert withdrawn["validity_status"] == "WITHDRAWN" and withdrawn["accepted"] is False
    assert withdrawn["reason"] == "statement_withdrawn"
    pinned_still = reference.resolve_contract_reference("user:client", contract_pinned, pinned, as_of=T5)
    assert pinned_still["accepted"] is True and pinned_still["claim_id"] == claim_id
