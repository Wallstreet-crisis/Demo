"""Attestation challenges: independent review outcomes, deposits and guarantee settlement.

These tests drive the real ``submit_challenge -> tick/review_challenge`` path
against isolated SQLite rooms and the offline deterministic adapter.  They
cover the four substantive review outcomes required by design 18 E01:

* ``OVERTURNED``  the reviewer changes the conclusion (append-only correction,
  challenger deposit refunded, guaranteed payout and service review fee paid
  from the service's reserved bond);
* ``UPHELD``      the reviewer keeps the original conclusion (no new statement,
  part of the deposit forfeited to the service/reviewer, guarantee released);
* ``INSUFFICIENT_MATERIAL`` the reviewer cannot determine the proposition
  (statement unchanged, split review fee, remainder refunded);
* ``NO_REVIEW`` / ``LATE`` a challenge that cannot be reviewed or is filed too
  late is recorded without charging a deposit or calling an adapter.

They also pin the settlement invariants: every payment has a stable business
key, replays never pay twice, the same bond reservation can never pay twice,
and the old statement/payment flows are never rolled back.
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
    T1,
    T1_30,
    base_request,
    env,  # noqa: F401 - pytest fixture
    open_case,
    SpyAdapter,
)

from ifrontier.infra.sqlite.db import get_connection  # noqa: E402
from ifrontier.services.attestation_registry import (  # noqa: E402
    CASE_ISSUED,
    CASE_OPEN,
    CHALLENGE_INSUFFICIENT,
    CHALLENGE_LATE,
    CHALLENGE_NO_REVIEW,
    CHALLENGE_OPEN,
    CHALLENGE_OVERTURNED,
    CHALLENGE_UPHELD,
    CLAIM_ACTIVE,
    CLAIM_SUPERSEDED,
    CONCLUSION_FOUND,
    CONCLUSION_NOT_FOUND,
)

T1_35 = "2026-12-17T10:35:00+00:00"
T1_37 = "2026-12-17T10:37:00+00:00"
T1_38 = "2026-12-17T10:38:00+00:00"
T1_39 = "2026-12-17T10:39:00+00:00"
T1_40 = "2026-12-17T10:40:00+00:00"

APPEAL_REVIEW_POLICY = {
    "mode": "INDEPENDENT",
    "reviewer_service_id": "registry:review",
    "allow_appeal": True,
    "max_review_levels": 2,
    "appeal_window_seconds": 300,
}

CLIENT = "user:client"
CHALLENGER = "user:subject"
BOND = "registry:default:bond"
SERVICE_OPERATING = "registry:default:operating"
REVIEWER_OPERATING = "registry:review:operating"

# Deposit 300.  On uphold: 100 review fee + 50 forfeit; on overturn: 60 service
# review fee + 200 payout; on insufficient: 80 split fee.  Deposits cover every
# challenger-borne obligation; the 1,000 guarantee covers every service-borne
# obligation (max 260) with room to spare.
CHALLENGE_POLICY = {
    "deposit": 300.0,
    "eligible": ["PARTIES"],
    "max_challenges": 1,
    "on_uphold": {"review_fee": 100.0, "review_fee_payer": "CHALLENGER", "forfeit_to_service": 50.0},
    "on_overturn": {
        "review_fee": 60.0,
        "review_fee_payer": "SERVICE",
        "payout_amount": 200.0,
        "payout_to": "CHALLENGER",
    },
    "on_insufficient": {"review_fee": 80.0, "review_fee_payer": "SPLIT"},
}

# SELF_FINAL terms cannot carry any review fee (there is no independent
# reviewer); the deposit/forfeit/payout terms still apply if a review were
# available, proving they are not charged when NO_REVIEW is recorded.
SELF_FINAL_CHALLENGE_POLICY = {
    "deposit": 300.0,
    "eligible": ["PARTIES"],
    "on_uphold": {"forfeit_to_service": 50.0},
    "on_overturn": {"payout_amount": 200.0, "payout_to": "CHALLENGER"},
    "on_insufficient": {},
}


def _request(**overrides):
    payload = dict(
        mode="EXCEPTION",
        fee=0.0,
        challenge_window_seconds=600,
        guarantee_limit=1_000.0,
        challenge_policy=dict(CHALLENGE_POLICY),
    )
    payload.update(overrides)
    return base_request(**payload)


def _open_and_issue(env, svc, *, original_signal: str, request_key: str, **overrides):
    """Open an exception case, submit one material and issue the original claim."""
    env.set_time(T1)
    request = _request(**overrides)
    case_id = open_case(svc, request=request, request_key=request_key, now=T1)
    svc.submit_material(
        case_id=case_id,
        actor_id=CLIENT,
        title="original evidence",
        text="original working paper",
        content={"signals": [original_signal], "trigger": True},
        request_key=f"{request_key}-m1",
        now=T1,
    )
    report = svc.tick(now=T1_30)
    assert report["adapter_calls"] == 1 and len(report["exception_reports"]) == 1
    claim_id = report["exception_reports"][0]["claim_id"]
    claim = svc.get_claim(CLIENT, claim_id, as_of=T1_30)
    assert claim["statement_kind"] == "OPINION" and claim["validity_status"] == CLAIM_ACTIVE
    return case_id, claim_id, claim


def _payments(svc, case_id):
    rows = svc.list_payments(observer_id=CLIENT, case_id=case_id)
    return {row["payment_key"]: row for row in rows}


def _ledger_count() -> int:
    return get_connection().execute("SELECT COUNT(*) AS n FROM ledger_entries").fetchone()["n"]


# ---------------------------------------------------------------------------
# OVERTURNED: correction appended, deposit refunded, bond pays the guarantee
# ---------------------------------------------------------------------------


def test_review_overturn_corrects_statement_and_pays_from_reserved_bond(env):
    env.new_room()
    spy = SpyAdapter()
    svc = env.service(adapters={"offline:deterministic": spy})
    env.fund(BOND, 10_000.0)
    case_id, claim_id, original = _open_and_issue(
        env, svc, original_signal="violation", request_key="ch-overturn"
    )
    assert original["conclusion"] == CONCLUSION_FOUND
    assert env.cash(CHALLENGER) == 100_000.0
    assert env.cash(BOND) == 10_000.0
    env.set_time(T1_35)

    filed = svc.submit_challenge(
        case_id=case_id,
        challenger_id=CHALLENGER,
        claim_id=claim_id,
        grounds="the invoice was for unrelated consulting outside the positive examples",
        materials=[{
            "title": "replacement invoice",
            "text": "unrelated consulting invoice",
            "content": {"signals": ["compliant"]},
        }],
        request_key="ch-overturn-1",
        now=T1_35,
    )
    challenge_id = filed["challenge_id"]
    assert filed["status"] == CHALLENGE_OPEN and filed["deposit_paid"] is True
    assert filed["deposit_amount"] == 300.0
    # The deposit is real money held in the case escrow, not a counter.
    assert env.cash(CHALLENGER) == 99_700.0
    assert env.cash(svc.get_case(CLIENT, case_id, as_of=T1_35)["escrow_account"]) == 300.0
    assert svc.adapter_call_count() == 1  # filing never calls the adapter

    # The scheduler runs the independent review; only the reviewer's adapter
    # call is added, and the challenge material decides the review.
    report = svc.tick(now=T1_35)
    assert report["errors"] == []
    assert report["adapter_calls"] == 1
    reviewed = [c for c in report["challenges_reviewed"] if c["challenge_id"] == challenge_id]
    assert len(reviewed) == 1 and reviewed[0]["ruling"] == CHALLENGE_OVERTURNED
    assert report["cases_closed"] == []
    ch = svc.get_challenge(CLIENT, challenge_id)
    assert ch["status"] == CHALLENGE_OVERTURNED and ch["final"] is True
    assert ch["deposit_status"] == "REFUNDED"
    assert ch["ruling_detail"]["finance_settled"] is True
    assert ch["ruling_detail"]["finance_outcome"] == CHALLENGE_OVERTURNED
    assert ch["ruling_detail"]["guarantee_consumed"] == 260.0

    # Append-only correction: old statement retained and superseded, new active.
    new_claim_id = reviewed[0]["claim_id"]
    assert new_claim_id and new_claim_id != claim_id
    old_view = svc.get_claim(CLIENT, claim_id, as_of=T1_35)
    assert old_view["validity_status"] == CLAIM_SUPERSEDED
    assert old_view["conclusion"] == CONCLUSION_FOUND
    assert old_view["superseded_by_claim_id"] == new_claim_id
    new_view = svc.get_claim(CLIENT, new_claim_id, as_of=T1_35)
    assert new_view["statement_kind"] == "CORRECTION" and new_view["version"] == 2
    assert new_view["conclusion"] == CONCLUSION_NOT_FOUND
    assert new_view["issuer_id"] == "registry:review"
    assert new_view["signer_id"] == "registry:review:reviewer"
    assert new_view["supersedes_claim_id"] == claim_id
    case = svc.get_case(CLIENT, case_id, as_of=T1_35)
    assert case["status"] == CASE_ISSUED
    assert case["current_claims"][original["root_claim_id"]] == new_claim_id
    assert case["guarantee_reserved"] == 0.0

    # Real settlement: deposit refunded; payout + review fee from the bond.
    assert env.cash(CHALLENGER) == 100_200.0  # 100,000 + 200 payout
    assert env.cash(BOND) == 9_740.0  # 10,000 - 200 payout - 60 service review fee
    assert env.cash(REVIEWER_OPERATING) == 60.0
    assert env.cash(SERVICE_OPERATING) == 0.0
    assert env.cash(case["escrow_account"]) == 0.0
    pays = _payments(svc, case_id)
    assert set(pays) == {
        f"challenge:{challenge_id}:deposit",
        f"challenge:{challenge_id}:deposit_refund",
        f"challenge:{challenge_id}:review_fee_service",
        f"challenge:{challenge_id}:guarantee_payout",
    }
    assert pays[f"challenge:{challenge_id}:review_fee_service"]["amount"] == 60.0
    assert pays[f"challenge:{challenge_id}:guarantee_payout"]["amount"] == 200.0
    assert pays[f"challenge:{challenge_id}:guarantee_payout"]["to_account"] == CHALLENGER
    # The single bond reservation was consumed exactly once, not released twice.
    reservations = get_connection().execute(
        "SELECT status, amount, consumed_amount, released_amount FROM attestation_bond_reservations "
        "WHERE ref_kind = 'CASE' AND ref_id = ?",
        (case_id,),
    ).fetchall()
    assert len(reservations) == 1
    assert reservations[0]["status"] == "CONSUMED"
    assert reservations[0]["consumed_amount"] == 260.0 and reservations[0]["released_amount"] == 740.0

    # Replaying the tick reuses the committed decision and never pays again.
    ledger_after = _ledger_count()
    replay = svc.tick(now=T1_35)
    assert replay["adapter_calls"] == 0 and replay["challenges_reviewed"] == []
    assert _ledger_count() == ledger_after
    assert env.cash(CHALLENGER) == 100_200.0 and env.cash(BOND) == 9_740.0
    assert len(_payments(svc, case_id)) == 4
    assert env.cash("user:mallory") == 100_000.0  # unaffected


# ---------------------------------------------------------------------------
# UPHELD: statement untouched, part of the deposit forfeited, bond released
# ---------------------------------------------------------------------------


def test_review_uphold_keeps_statement_and_forfeits_agreed_deposit_part(env):
    env.new_room()
    spy = SpyAdapter()
    svc = env.service(adapters={"offline:deterministic": spy})
    env.fund(BOND, 10_000.0)
    case_id, claim_id, original = _open_and_issue(
        env, svc, original_signal="compliant", request_key="ch-uphold"
    )
    assert original["conclusion"] == CONCLUSION_NOT_FOUND
    env.set_time(T1_35)

    filed = svc.submit_challenge(
        case_id=case_id,
        challenger_id=CHALLENGER,
        claim_id=claim_id,
        grounds="the agency missed evidence of technical support",
        materials=[{
            "title": "compliance note",
            "text": "no violation found on review",
            "content": {"signals": ["compliant"]},
        }],
        request_key="ch-uphold-1",
        now=T1_35,
    )
    challenge_id = filed["challenge_id"]
    assert env.cash(CHALLENGER) == 99_700.0

    report = svc.tick(now=T1_35)
    assert report["errors"] == []
    assert report["adapter_calls"] == 1
    reviewed = [c for c in report["challenges_reviewed"] if c["challenge_id"] == challenge_id]
    assert reviewed and reviewed[0]["ruling"] == CHALLENGE_UPHELD
    # Same conclusion: the statement is upheld and no correction is appended.
    assert reviewed[0]["claim_id"] is None
    ch = svc.get_challenge(CLIENT, challenge_id)
    assert ch["status"] == CHALLENGE_UPHELD and ch["final"] is True
    assert ch["deposit_status"] == "PARTIAL"
    assert ch["ruling_detail"]["finance_settled"] is True
    assert ch["ruling_detail"]["guarantee_consumed"] == 0.0
    claims = svc.list_claims(CLIENT, case_id, as_of=T1_35)
    assert [c["claim_id"] for c in claims] == [claim_id]
    assert claims[0]["validity_status"] == CLAIM_ACTIVE
    assert claims[0]["conclusion"] == CONCLUSION_NOT_FOUND

    # Deposit 300: 100 review fee + 50 forfeit, 150 refunded to the challenger.
    assert env.cash(CHALLENGER) == 99_850.0  # 100,000 - 150 net
    assert env.cash(REVIEWER_OPERATING) == 100.0
    assert env.cash(SERVICE_OPERATING) == 50.0
    assert env.cash(BOND) == 10_000.0  # nothing paid from the bond
    assert env.cash(svc.get_case(CLIENT, case_id, as_of=T1_35)["escrow_account"]) == 0.0
    pays = _payments(svc, case_id)
    assert set(pays) == {
        f"challenge:{challenge_id}:deposit",
        f"challenge:{challenge_id}:review_fee_challenger",
        f"challenge:{challenge_id}:deposit_forfeit",
        f"challenge:{challenge_id}:deposit_refund",
    }
    assert pays[f"challenge:{challenge_id}:review_fee_challenger"]["amount"] == 100.0
    assert pays[f"challenge:{challenge_id}:review_fee_challenger"]["to_account"] == REVIEWER_OPERATING
    assert pays[f"challenge:{challenge_id}:deposit_forfeit"]["amount"] == 50.0
    assert pays[f"challenge:{challenge_id}:deposit_forfeit"]["to_account"] == SERVICE_OPERATING
    assert pays[f"challenge:{challenge_id}:deposit_refund"]["amount"] == 150.0

    # The guarantee reservation is released (consumed 0), never left dangling.
    reservation = get_connection().execute(
        "SELECT status, consumed_amount, released_amount FROM attestation_bond_reservations "
        "WHERE ref_kind = 'CASE' AND ref_id = ?",
        (case_id,),
    ).fetchone()
    assert reservation["status"] == "RELEASED"
    assert reservation["consumed_amount"] == 0.0 and reservation["released_amount"] == 1_000.0
    case = svc.get_case(CLIENT, case_id, as_of=T1_35)
    assert case["status"] == CASE_ISSUED and case["guarantee_reserved"] == 0.0

    # Replay is idempotent: no second adapter call, payment or forfeit.
    ledger_after = _ledger_count()
    replay = svc.tick(now=T1_35)
    assert replay["adapter_calls"] == 0 and replay["challenges_reviewed"] == []
    assert _ledger_count() == ledger_after
    assert env.cash(CHALLENGER) == 99_850.0 and env.cash(REVIEWER_OPERATING) == 100.0


# ---------------------------------------------------------------------------
# INSUFFICIENT_MATERIAL: no correction, split review fee, remainder refunded
# ---------------------------------------------------------------------------


def test_review_insufficient_material_leaves_statement_and_splits_fee(env):
    env.new_room()
    spy = SpyAdapter()
    svc = env.service(adapters={"offline:deterministic": spy})
    env.fund(BOND, 10_000.0)
    case_id, claim_id, original = _open_and_issue(
        env, svc, original_signal="violation", request_key="ch-insufficient"
    )
    assert original["conclusion"] == CONCLUSION_FOUND
    env.set_time(T1_35)

    filed = svc.submit_challenge(
        case_id=case_id,
        challenger_id=CHALLENGER,
        claim_id=claim_id,
        grounds="the replacement record is incomplete and unclear",
        materials=[{
            "title": "unclear record",
            "text": "the record neither supports nor excludes support",
            "content": {"signals": ["unclear"]},
        }],
        request_key="ch-insufficient-1",
        now=T1_35,
    )
    challenge_id = filed["challenge_id"]
    assert env.cash(CHALLENGER) == 99_700.0

    report = svc.tick(now=T1_35)
    assert report["errors"] == []
    assert report["adapter_calls"] == 1
    reviewed = [c for c in report["challenges_reviewed"] if c["challenge_id"] == challenge_id]
    assert reviewed and reviewed[0]["ruling"] == CHALLENGE_INSUFFICIENT
    assert reviewed[0]["claim_id"] is None
    ch = svc.get_challenge(CLIENT, challenge_id)
    assert ch["status"] == CHALLENGE_INSUFFICIENT and ch["final"] is True
    assert ch["deposit_status"] == "PARTIAL"
    assert ch["ruling_detail"]["finance_settled"] is True
    assert ch["ruling_detail"]["finance_outcome"] == CHALLENGE_INSUFFICIENT
    assert ch["ruling_detail"]["guarantee_consumed"] == 40.0
    # The original finding stands; no replacement statement was created.
    claims = svc.list_claims(CLIENT, case_id, as_of=T1_35)
    assert [c["claim_id"] for c in claims] == [claim_id]
    assert claims[0]["conclusion"] == CONCLUSION_FOUND and claims[0]["validity_status"] == CLAIM_ACTIVE

    # Deposit 300: 40 challenger fee + 40 service fee, 260 refunded.
    assert env.cash(CHALLENGER) == 99_960.0  # 100,000 - 40 net
    assert env.cash(REVIEWER_OPERATING) == 80.0
    assert env.cash(BOND) == 9_960.0  # 40 service review fee
    assert env.cash(SERVICE_OPERATING) == 0.0
    assert env.cash(svc.get_case(CLIENT, case_id, as_of=T1_35)["escrow_account"]) == 0.0
    pays = _payments(svc, case_id)
    assert set(pays) == {
        f"challenge:{challenge_id}:deposit",
        f"challenge:{challenge_id}:review_fee_challenger",
        f"challenge:{challenge_id}:review_fee_service",
        f"challenge:{challenge_id}:deposit_refund",
    }
    assert pays[f"challenge:{challenge_id}:review_fee_challenger"]["amount"] == 40.0
    assert pays[f"challenge:{challenge_id}:review_fee_service"]["amount"] == 40.0
    assert pays[f"challenge:{challenge_id}:deposit_refund"]["amount"] == 260.0
    reservation = get_connection().execute(
        "SELECT status, consumed_amount, released_amount FROM attestation_bond_reservations "
        "WHERE ref_kind = 'CASE' AND ref_id = ?",
        (case_id,),
    ).fetchone()
    assert reservation["status"] == "CONSUMED"
    assert reservation["consumed_amount"] == 40.0 and reservation["released_amount"] == 960.0
    assert svc.get_case(CLIENT, case_id, as_of=T1_35)["guarantee_reserved"] == 0.0

    ledger_after = _ledger_count()
    replay = svc.tick(now=T1_35)
    assert replay["adapter_calls"] == 0 and replay["challenges_reviewed"] == []
    assert _ledger_count() == ledger_after


# ---------------------------------------------------------------------------
# NO_REVIEW / LATE: recorded without deposit, adapter call or statement change
# ---------------------------------------------------------------------------


def test_self_final_and_late_challenges_are_recorded_without_deposit_or_review(env):
    # 1) SELF_FINAL terms: no independent review seat, so a filed challenge is
    #    recorded as NO_REVIEW and the original statement stands.
    env.new_room()
    spy = SpyAdapter()
    svc = env.service(adapters={"offline:deterministic": spy})
    env.fund(BOND, 10_000.0)
    case_id, claim_id, original = _open_and_issue(
        env,
        svc,
        original_signal="violation",
        request_key="ch-self-final",
        review_policy={"mode": "SELF_FINAL"},
        challenge_policy=dict(SELF_FINAL_CHALLENGE_POLICY),
    )
    calls_before = svc.adapter_call_count()
    ledger_before = _ledger_count()
    env.set_time(T1_35)
    filed = svc.submit_challenge(
        case_id=case_id,
        challenger_id=CHALLENGER,
        claim_id=claim_id,
        grounds="challenge before a self-final officer",
        materials=[{"title": "note", "text": "no review", "content": {"signals": ["compliant"]}}],
        request_key="ch-self-final-1",
        now=T1_35,
    )
    assert filed["status"] == CHALLENGE_NO_REVIEW and filed["ruling"] == CHALLENGE_NO_REVIEW
    assert filed["final"] is True and filed["deposit_paid"] is False and filed["deposit_amount"] == 0.0
    ch = svc.get_challenge(CLIENT, filed["challenge_id"])
    assert ch["status"] == CHALLENGE_NO_REVIEW
    # No deposit charged, no ledger movement, no adapter call, no new statement.
    assert env.cash(CHALLENGER) == 100_000.0
    assert _ledger_count() == ledger_before
    assert svc.adapter_call_count() == calls_before
    claims = svc.list_claims(CLIENT, case_id, as_of=T1_35)
    assert [c["claim_id"] for c in claims] == [claim_id]
    assert claims[0]["validity_status"] == CLAIM_ACTIVE

    # 2) LATE: after the statement's challengeable_until (10:31 for a 60s
    #    window) the filing is recorded as LATE; still no deposit or review.
    env.new_room()
    spy2 = SpyAdapter()
    svc2 = env.service(adapters={"offline:deterministic": spy2})
    env.fund(BOND, 10_000.0)
    case_id2, claim_id2, _original2 = _open_and_issue(
        env, svc2, original_signal="violation", request_key="ch-late", challenge_window_seconds=60
    )
    calls_before2 = svc2.adapter_call_count()
    ledger_before2 = _ledger_count()
    env.set_time(T1_35)
    late = svc2.submit_challenge(
        case_id=case_id2,
        challenger_id=CHALLENGER,
        claim_id=claim_id2,
        grounds="late evidence",
        materials=[{"title": "late note", "text": "late", "content": {"signals": ["compliant"]}}],
        request_key="ch-late-1",
        now=T1_35,
    )
    assert late["status"] == CHALLENGE_LATE and late["ruling"] == CHALLENGE_LATE
    assert late["final"] is True and late["deposit_paid"] is False and late["deposit_amount"] == 0.0
    assert env.cash(CHALLENGER) == 100_000.0
    assert _ledger_count() == ledger_before2
    assert svc2.adapter_call_count() == calls_before2
    assert [c["claim_id"] for c in svc2.list_claims(CLIENT, case_id2, as_of=T1_35)] == [claim_id2]
    # Only the original issuing report reached an adapter; the late filing did not.
    assert len(spy2.calls) == 1 and calls_before2 == 1


# ---------------------------------------------------------------------------
# Appeal window: deferred finalisation and appeal outcome use the baseline
# ---------------------------------------------------------------------------


def test_unappealed_ruling_settles_only_after_the_appeal_window_closes(env):
    env.new_room()
    spy = SpyAdapter()
    svc = env.service(adapters={"offline:deterministic": spy})
    env.fund(BOND, 10_000.0)
    case_id, claim_id, _original = _open_and_issue(
        env,
        svc,
        original_signal="violation",
        request_key="ch-deferred",
        review_policy=dict(APPEAL_REVIEW_POLICY),
    )
    env.set_time(T1_35)

    filed = svc.submit_challenge(
        case_id=case_id,
        challenger_id=CHALLENGER,
        claim_id=claim_id,
        grounds="the invoice was unrelated consulting",
        materials=[{"title": "replacement", "text": "consulting", "content": {"signals": ["compliant"]}}],
        request_key="ch-deferred-1",
        now=T1_35,
    )
    challenge_id = filed["challenge_id"]
    report = svc.tick(now=T1_35)
    assert report["errors"] == []
    reviewed = [c for c in report["challenges_reviewed"] if c["challenge_id"] == challenge_id]
    assert reviewed and reviewed[0]["ruling"] == CHALLENGE_OVERTURNED
    # The correction is already on record, but money waits for the appeal window.
    ch = svc.get_challenge(CLIENT, challenge_id)
    assert ch["status"] == CHALLENGE_OVERTURNED and ch["final"] is False
    assert ch["appeal_deadline"] == T1_40
    assert ch["ruling_detail"]["finance_settled"] is False
    assert env.cash(CHALLENGER) == 99_700.0  # deposit still escrowed
    assert env.cash(BOND) == 10_000.0
    assert env.cash(REVIEWER_OPERATING) == 0.0
    assert env.cash(SERVICE_OPERATING) == 0.0
    assert len(_payments(svc, case_id)) == 1  # only the deposit so far

    # One second before the deadline nothing settles; no adapter is called again.
    before = svc.tick(now=T1_39)
    assert before["adapter_calls"] == 0 and before["challenges_finalized"] == []
    assert svc.get_challenge(CLIENT, challenge_id)["final"] is False
    assert env.cash(CHALLENGER) == 99_700.0 and env.cash(BOND) == 10_000.0

    # At the deadline the unappealed ruling becomes final and settles exactly once.
    at_deadline = svc.tick(now=T1_40)
    assert at_deadline["errors"] == [] and at_deadline["adapter_calls"] == 0
    finalized = [c for c in at_deadline["challenges_finalized"] if c["challenge_id"] == challenge_id]
    assert len(finalized) == 1 and finalized[0]["ruling"] == CHALLENGE_OVERTURNED
    ch = svc.get_challenge(CLIENT, challenge_id)
    assert ch["final"] is True and ch["ruling_detail"]["finance_settled"] is True
    assert ch["ruling_detail"]["finance_outcome"] == CHALLENGE_OVERTURNED
    assert ch["deposit_status"] == "REFUNDED"
    assert env.cash(CHALLENGER) == 100_200.0  # refunded 300 + 200 payout
    assert env.cash(BOND) == 9_740.0
    assert env.cash(REVIEWER_OPERATING) == 60.0
    assert env.cash(SERVICE_OPERATING) == 0.0
    assert env.cash(svc.get_case(CLIENT, case_id, as_of=T1_40)["escrow_account"]) == 0.0
    pays = _payments(svc, case_id)
    assert set(pays) == {
        f"challenge:{challenge_id}:deposit",
        f"challenge:{challenge_id}:deposit_refund",
        f"challenge:{challenge_id}:review_fee_service",
        f"challenge:{challenge_id}:guarantee_payout",
    }

    # A replay after finalisation neither re-settles nor re-calls the adapter.
    ledger_after = _ledger_count()
    replay = svc.tick(now=T1_40)
    assert replay["adapter_calls"] == 0 and replay["challenges_finalized"] == []
    assert _ledger_count() == ledger_after
    assert len(_payments(svc, case_id)) == 4


def test_appeal_restores_baseline_and_settles_the_overall_outcome(env):
    env.new_room()
    spy = SpyAdapter()
    svc = env.service(adapters={"offline:deterministic": spy})
    env.fund(BOND, 10_000.0)
    case_id, claim_id, original = _open_and_issue(
        env,
        svc,
        original_signal="violation",
        request_key="ch-appeal",
        review_policy=dict(APPEAL_REVIEW_POLICY),
    )
    original_conclusion = original["conclusion"]
    assert original_conclusion == CONCLUSION_FOUND
    env.set_time(T1_35)

    filed = svc.submit_challenge(
        case_id=case_id,
        challenger_id=CHALLENGER,
        claim_id=claim_id,
        grounds="the invoice was unrelated consulting",
        materials=[{"title": "replacement", "text": "consulting", "content": {"signals": ["compliant"]}}],
        request_key="ch-appeal-1",
        now=T1_35,
    )
    parent_id = filed["challenge_id"]
    first = svc.tick(now=T1_35)
    assert first["errors"] == []
    parent = svc.get_challenge(CLIENT, parent_id)
    assert parent["status"] == CHALLENGE_OVERTURNED and parent["final"] is False
    first_correction = svc.get_case(CLIENT, case_id, as_of=T1_35)["current_claims"][original["root_claim_id"]]
    assert first_correction != claim_id
    assert svc.get_claim(CLIENT, first_correction, as_of=T1_35)["conclusion"] == CONCLUSION_NOT_FOUND
    assert env.cash(CHALLENGER) == 99_700.0 and env.cash(BOND) == 10_000.0

    # Appeal inside the window with new positive evidence; no additional deposit.
    env.set_time(T1_37)
    appeal = svc.submit_challenge(
        case_id=case_id,
        challenger_id=CHALLENGER,
        grounds="the replacement invoice does not exclude the original positive evidence",
        appeal_of=parent_id,
        materials=[{"title": "appeal evidence", "text": "paid training record", "content": {"signals": ["violation"]}}],
        request_key="ch-appeal-2",
        now=T1_37,
    )
    appeal_id = appeal["challenge_id"]
    assert appeal["status"] == CHALLENGE_OPEN and appeal["deposit_amount"] == 0.0
    assert env.cash(CHALLENGER) == 99_700.0  # no second deposit
    parent_now = svc.get_challenge(CLIENT, parent_id)
    assert parent_now["final"] is True
    assert parent_now["ruling_detail"]["appealed_by"] == appeal_id

    # The appeal review runs; the final conclusion matches the *baseline*
    # (original FOUND), so the ultimate outcome is UPHELD even though the
    # first-level ruling was OVERTURNED.
    env.set_time(T1_38)
    second = svc.tick(now=T1_38)
    assert second["errors"] == [] and second["adapter_calls"] == 1
    reviewed = [c for c in second["challenges_reviewed"] if c["challenge_id"] == appeal_id]
    assert reviewed and reviewed[0]["ruling"] == CHALLENGE_OVERTURNED
    appeal_view = svc.get_challenge(CLIENT, appeal_id)
    assert appeal_view["status"] == CHALLENGE_OVERTURNED and appeal_view["final"] is True
    assert appeal_view["ruling_detail"]["finance_settled"] is True
    assert appeal_view["ruling_detail"]["finance_outcome"] == CHALLENGE_UPHELD
    assert appeal_view["deposit_status"] == "PARTIAL"

    # Chain: original FOUND -> correction NOT_FOUND -> appeal correction FOUND.
    claims = svc.list_claims(CLIENT, case_id, as_of=T1_38)
    assert len(claims) == 3
    by_id = {c["claim_id"]: c for c in claims}
    assert by_id[claim_id]["validity_status"] == CLAIM_SUPERSEDED
    assert by_id[first_correction]["validity_status"] == CLAIM_SUPERSEDED
    final_tip = svc.get_case(CLIENT, case_id, as_of=T1_38)["current_claims"][original["root_claim_id"]]
    assert final_tip not in {claim_id, first_correction}
    tip = svc.get_claim(CLIENT, final_tip, as_of=T1_38)
    assert tip["conclusion"] == CONCLUSION_FOUND and tip["version"] == 3
    assert tip["statement_kind"] == "CORRECTION"

    # Ultimate UPHELD settlement: 100 fee + 50 forfeit, 150 refunded; bond
    # untouched, guarantee released, no double payout for the first-level ruling.
    assert env.cash(CHALLENGER) == 99_850.0  # 100,000 - 150 net
    assert env.cash(REVIEWER_OPERATING) == 100.0
    assert env.cash(SERVICE_OPERATING) == 50.0
    assert env.cash(BOND) == 10_000.0
    assert env.cash(svc.get_case(CLIENT, case_id, as_of=T1_38)["escrow_account"]) == 0.0
    pays = _payments(svc, case_id)
    assert set(pays) == {
        f"challenge:{parent_id}:deposit",
        f"challenge:{parent_id}:review_fee_challenger",
        f"challenge:{parent_id}:deposit_forfeit",
        f"challenge:{parent_id}:deposit_refund",
    }
    reservation = get_connection().execute(
        "SELECT status, consumed_amount, released_amount FROM attestation_bond_reservations "
        "WHERE ref_kind = 'CASE' AND ref_id = ?",
        (case_id,),
    ).fetchone()
    assert reservation["status"] == "RELEASED"
    assert reservation["consumed_amount"] == 0.0 and reservation["released_amount"] == 1_000.0
    root_now = svc.get_challenge(CLIENT, parent_id)
    assert root_now["deposit_status"] == "PARTIAL"
    assert root_now["ruling_detail"]["finance_settled"] is True
    assert root_now["ruling_detail"]["finance_outcome"] == CHALLENGE_UPHELD

    # Replaying the tick never re-settles the first-level or appeal outcome.
    ledger_after = _ledger_count()
    replay = svc.tick(now=T1_38)
    assert replay["adapter_calls"] == 0 and replay["challenges_reviewed"] == []
    assert _ledger_count() == ledger_after
    assert env.cash(CHALLENGER) == 99_850.0 and env.cash(BOND) == 10_000.0
