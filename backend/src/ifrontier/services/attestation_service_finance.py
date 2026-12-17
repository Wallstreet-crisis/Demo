"""Attestation challenge/review money settlement and deferred finalisation."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping
from uuid import uuid4

from ifrontier.services.attestation_registry import (
    BondCapacityError,
    PaymentError,
    _atomic_write,
    _load_case,
    _load_challenge,
    _load_service,
)
from ifrontier.infra.sqlite import attestations as store
from ifrontier.services import attestation_registry as reg


class _ReviewFinanceMixin:
    """Real-money settlement for review outcomes and deferred challenge finalisation."""

    def _settle_finances(
        self,
        *,
        root_challenge: Mapping[str, Any],
        challenge: Mapping[str, Any],
        case: Mapping[str, Any],
        service: Mapping[str, Any],
        reviewer: Mapping[str, Any] | None,
        outcome: str,
        now_iso: str,
        now_dt: datetime,
    ) -> dict[str, Any]:
        """Real economic settlement of one final ruling (idempotent).

        Challenger deposit (escrow), review fee and guarantee payouts are new
        ledger transfers; old payments are never reversed.  Service-borne
        payouts come from the bond account and consume the case's active bond
        reservation, so the same pledge can never pay twice.  If the policy did
        not configure a payout, only the statement correction occurs (any new
        compensation must be a separate real contract/payment).
        """
        root = self._root_challenge(root_challenge)
        root_detail = dict(root.get("ruling_detail") or {})
        if root_detail.get("finance_settled"):
            return {"settled": False, "idempotent": True, "outcome": outcome}
        root_id = root["challenge_id"]
        challenger = root["challenger_id"]
        deposit = float(root.get("deposit_amount") or 0.0)
        escrow = case["escrow_account"]
        rules = (case.get("policy") or {}).get("challenge") or {}
        rule_key = {
            reg.CHALLENGE_UPHELD: "on_uphold",
            reg.CHALLENGE_OVERTURNED: "on_overturn",
            reg.CHALLENGE_INSUFFICIENT: "on_insufficient",
        }.get(outcome)
        if rule_key is None:
            return {"settled": False, "idempotent": True, "outcome": outcome}
        rule = rules.get(rule_key) or {}
        reviewer_acct = (reviewer or {}).get("operating_account")
        challenger_fee = float(rule.get("challenger_fee") or 0.0)
        service_fee = float(rule.get("service_fee") or 0.0)
        forfeit = float(rule.get("forfeit_to_service") or 0.0) if outcome == reg.CHALLENGE_UPHELD else 0.0
        payout_amount = float(rule.get("payout_amount") or 0.0) if outcome == reg.CHALLENGE_OVERTURNED else 0.0
        client_share = float(rule.get("client_share") or 0.0) if outcome == reg.CHALLENGE_OVERTURNED else 0.0
        payout_to = str(rule.get("payout_to") or "CHALLENGER")

        remaining = deposit
        deposit_out = 0.0
        if challenger_fee > 0 or forfeit > 0:
            if challenger_fee + forfeit > remaining + 1e-9:
                raise PaymentError(
                    "challenger deposit is insufficient for the configured review fee/forfeit"
                )
        if challenger_fee > 0:
            if not reviewer_acct:
                raise PaymentError("reviewer operating account is unavailable for the review fee")
            self._apply_payment(
                payment_key=f"challenge:{root_id}:review_fee_challenger",
                from_account=escrow,
                to_account=reviewer_acct,
                amount=challenger_fee,
                kind="REVIEW_FEE",
                case_id=case["case_id"],
                challenge_id=root_id,
                now_iso=now_iso,
                actor_id=challenger,
                note="challenger-borne review fee",
            )
            remaining -= challenger_fee
            deposit_out += challenger_fee
        if forfeit > 0:
            self._apply_payment(
                payment_key=f"challenge:{root_id}:deposit_forfeit",
                from_account=escrow,
                to_account=service["operating_account"],
                amount=forfeit,
                kind="DEPOSIT_FORFEIT",
                case_id=case["case_id"],
                challenge_id=root_id,
                now_iso=now_iso,
                actor_id=challenger,
                note="dismissed challenge: agreed part of deposit forfeited to the service",
            )
            remaining -= forfeit
            deposit_out += forfeit
        if remaining > 1e-9:
            self._apply_payment(
                payment_key=f"challenge:{root_id}:deposit_refund",
                from_account=escrow,
                to_account=challenger,
                amount=remaining,
                kind="DEPOSIT_REFUND",
                case_id=case["case_id"],
                challenge_id=root_id,
                now_iso=now_iso,
                actor_id=challenger,
                note="challenge deposit returned to the challenger",
            )
        deposit_status = "NONE"
        if deposit > 1e-9:
            if deposit_out <= 1e-9:
                deposit_status = "REFUNDED"
            elif remaining <= 1e-9:
                deposit_status = "FORFEITED"
            else:
                deposit_status = "PARTIAL"

        guarantee_out = service_fee + payout_amount + client_share
        reservation = self._reservation_for(ref_kind="CASE", ref_id=case["case_id"])
        if guarantee_out > 1e-9:
            if reservation is None or str(reservation.get("status")) != reg.RESERVATION_ACTIVE:
                raise BondCapacityError("no active guarantee reservation is available for this ruling")
            if guarantee_out > float(reservation.get("amount") or 0.0) + 1e-9:
                raise BondCapacityError("guarantee reservation is insufficient for the configured payout")
            if service_fee > 0:
                if not reviewer_acct:
                    raise PaymentError("reviewer operating account is unavailable for the service review fee")
                self._apply_payment(
                    payment_key=f"challenge:{root_id}:review_fee_service",
                    from_account=service["bond_account"],
                    to_account=reviewer_acct,
                    amount=service_fee,
                    kind="REVIEW_FEE",
                    case_id=case["case_id"],
                    challenge_id=root_id,
                    now_iso=now_iso,
                    actor_id=service["service_id"],
                    note="service-borne review fee paid from the reserved bond",
                )
            if payout_amount > 0:
                if payout_to == "CHALLENGER":
                    dest = challenger
                elif payout_to == "CLIENT":
                    dest = case["client_id"]
                else:
                    dest = payout_to
                self._apply_payment(
                    payment_key=f"challenge:{root_id}:guarantee_payout",
                    from_account=service["bond_account"],
                    to_account=dest,
                    amount=payout_amount,
                    kind="GUARANTEE_PAYOUT",
                    case_id=case["case_id"],
                    challenge_id=root_id,
                    now_iso=now_iso,
                    actor_id=service["service_id"],
                    note="result-liability payout from the reserved bond",
                )
            if client_share > 0:
                self._apply_payment(
                    payment_key=f"challenge:{root_id}:client_share",
                    from_account=service["bond_account"],
                    to_account=case["client_id"],
                    amount=client_share,
                    kind="CLIENT_SHARE",
                    case_id=case["case_id"],
                    challenge_id=root_id,
                    now_iso=now_iso,
                    actor_id=service["service_id"],
                    note="client share of the result-liability payout",
                )
        if reservation is not None and str(reservation.get("status")) == reg.RESERVATION_ACTIVE:
            self._close_reservation(
                reservation["reservation_id"],
                consumed=guarantee_out,
                now_iso=now_iso,
                note=f"ruling {outcome} closed the guarantee",
            )
        store.update_row(store.TABLE_CASES, "case_id", case["case_id"], {"guarantee_reserved": 0.0})

        root_detail["finance_settled"] = True
        root_detail["finance_outcome"] = outcome
        root_detail["deposit_status"] = deposit_status
        root_detail["guarantee_consumed"] = round(guarantee_out, 6)
        root_detail["review_fee"] = round(challenger_fee + service_fee, 6)
        root_detail["payout_amount"] = round(payout_amount, 6)
        root_detail["client_share"] = round(client_share, 6)
        root_detail["forfeit_to_service"] = round(forfeit, 6)
        store.update_row(
            store.TABLE_CHALLENGES,
            "challenge_id",
            root_id,
            {
                "deposit_status": deposit_status,
                "ruling_json": root_detail,
                "updated_at": now_iso,
            },
        )
        # The appeal row (if any) shares the root deposit status for reporting.
        if challenge["challenge_id"] != root_id:
            detail = dict(challenge.get("ruling_detail") or {})
            detail["finance_settled"] = True
            detail["finance_outcome"] = outcome
            detail["deposit_status"] = deposit_status
            store.update_row(
                store.TABLE_CHALLENGES,
                "challenge_id",
                challenge["challenge_id"],
                {"deposit_status": deposit_status, "ruling_json": detail, "updated_at": now_iso},
            )
        return {
            "settled": True,
            "idempotent": False,
            "outcome": outcome,
            "deposit_status": deposit_status,
            "guarantee_consumed": round(guarantee_out, 6),
            "review_fee": round(challenger_fee + service_fee, 6),
            "payout_amount": round(payout_amount, 6),
            "client_share": round(client_share, 6),
            "forfeit_to_service": round(forfeit, 6),
        }

    def _rule_no_review(
        self,
        *,
        challenge: Mapping[str, Any],
        case: Mapping[str, Any],
        service: Mapping[str, Any],
        reviewer: Mapping[str, Any] | None,
        reason: str,
        now_dt: datetime,
        now_iso: str,
    ) -> dict[str, Any]:
        """Record ``NO_REVIEW``: refund any deposit, release the guarantee, no payout.

        Only one deposit exists per challenge chain (the root deposit); an
        appeal that cannot be reviewed returns the same escrowed deposit.  If
        no statement existed yet (no-objection), an ``INCOMPLETE`` procedural
        record is issued instead of a default pass; a periodic/exception
        original statement is left untouched.
        """
        root = self._root_challenge(challenge)
        root_id = root["challenge_id"]
        detail = dict(root.get("ruling_detail") or {})
        if not detail.get("finance_settled"):
            deposit = float(root.get("deposit_amount") or 0.0)
            if deposit > 1e-9 and str(root.get("deposit_status")) == "ESCROWED":
                self._apply_payment(
                    payment_key=f"challenge:{root_id}:deposit_refund",
                    from_account=case["escrow_account"],
                    to_account=root["challenger_id"],
                    amount=deposit,
                    kind="DEPOSIT_REFUND",
                    case_id=case["case_id"],
                    challenge_id=root_id,
                    now_iso=now_iso,
                    actor_id=root["challenger_id"],
                    note="deposit refunded because no independent review was available",
                )
            reservation = self._reservation_for(ref_kind="CASE", ref_id=case["case_id"])
            if reservation is not None and str(reservation.get("status")) == reg.RESERVATION_ACTIVE:
                self._close_reservation(reservation["reservation_id"], consumed=0.0, now_iso=now_iso, note="no review; guarantee released")
            store.update_row(store.TABLE_CASES, "case_id", case["case_id"], {"guarantee_reserved": 0.0})
            detail["finance_settled"] = True
            detail["finance_outcome"] = reg.CHALLENGE_NO_REVIEW
            detail["deposit_status"] = "REFUNDED" if deposit > 1e-9 and str(root.get("deposit_status")) == "ESCROWED" else str(root.get("deposit_status") or "NONE")
            store.update_row(
                store.TABLE_CHALLENGES,
                "challenge_id",
                root_id,
                {"deposit_status": detail["deposit_status"], "ruling_json": detail, "updated_at": now_iso},
            )
            root = _load_challenge(root_id) or root

        claims = self._claim_rows_for_case(case["case_id"])
        target = self._resolve_challenge_target(challenge, claims) if challenge.get("claim_id") else None
        root_chain_exists = target is not None or any(
            c["root_claim_id"] == c["claim_id"] and not str(c.get("decision_key") or "").startswith("review-claim:")
            for c in claims
        )
        new_claim: dict[str, Any] | None = None
        if target is None and not root_chain_exists:
            new_claim, _ = self._create_claim(
                case,
                decision_key=f"review-incomplete:{challenge['challenge_id']}",
                statement_kind=reg.KIND_OPINION,
                conclusion=reg.CONCLUSION_INCOMPLETE,
                issued_at_iso=now_iso,
                issued_dt=now_dt,
                investigated=False,
                period_index=None,
                observation_start=case["observation_start"],
                observation_end=case["observation_end"],
                basis={
                    "basis": "review_unavailable",
                    "reason": str(reason or "no independent review available"),
                    "investigated": False,
                    "caveat": "procedural record only; neither a finding of violation nor of compliance",
                },
                evidence_refs=[],
                signer_id=f"{case['service_id']}:officer",
                challengeable_until=None,
            )
        detail = dict(challenge.get("ruling_detail") or {})
        detail.update(
            {
                "finance_settled": True,
                "finance_outcome": reg.CHALLENGE_NO_REVIEW,
                "reason": str(reason or ""),
                "new_claim_id": new_claim["claim_id"] if new_claim else None,
            }
        )
        store.update_row(
            store.TABLE_CHALLENGES,
            "challenge_id",
            challenge["challenge_id"],
            {
                "status": reg.CHALLENGE_NO_REVIEW,
                "ruling": reg.CHALLENGE_NO_REVIEW,
                "ruling_reason": str(reason or ""),
                "ruled_at": now_iso,
                "final": 1,
                "appeal_deadline": None,
                "ruling_json": detail,
                "updated_at": now_iso,
            },
        )
        review_id = str(uuid4())
        store.insert_row(
            store.TABLE_REVIEWS,
            {
                "review_id": review_id,
                "challenge_id": challenge["challenge_id"],
                "case_id": case["case_id"],
                "claim_id": challenge.get("claim_id"),
                "review_level": int(challenge.get("review_level") or 1),
                "reviewer_id": str(challenge.get("reviewer_id") or ""),
                "decision_key": f"review:{challenge['challenge_id']}",
                "outcome": reg.CHALLENGE_NO_REVIEW,
                "new_conclusion": new_claim["conclusion"] if new_claim else None,
                "reason": str(reason or ""),
                "adapter_call_id": None,
                "reviewed_at": now_iso,
                "basis_json": {"basis": "no_review", "reason": str(reason or "")},
                "final": 1,
            },
        )
        current = _load_case(case["case_id"]) or case
        if str(current.get("status")) not in reg._CASE_TERMINAL_STATES:
            store.update_row(
                store.TABLE_CASES,
                "case_id",
                case["case_id"],
                {"status": reg.CASE_ISSUED, "status_reason": "no independent review available"},
            )
        self._emit(
            "attestation.challenge_ruled",
            actor_id="system:attestation",
            payload={
                "challenge_id": challenge["challenge_id"],
                "case_id": case["case_id"],
                "ruling": reg.CHALLENGE_NO_REVIEW,
                "reason": str(reason or ""),
                "final": True,
                "new_claim_id": new_claim["claim_id"] if new_claim else None,
            },
            now=now_dt,
        )
        stored = _load_challenge(challenge["challenge_id"])
        return {
            "challenge_id": challenge["challenge_id"],
            "status": reg.CHALLENGE_NO_REVIEW,
            "ruling": reg.CHALLENGE_NO_REVIEW,
            "final": True,
            "claim_id": new_claim["claim_id"] if new_claim else None,
            "idempotent": False,
            "pending": False,
            "challenge": self._challenge_view(stored, case=current, service=service, reviewer=reviewer),
        }

    def _finalize_deferred_challenge(self, challenge_id: str, now_dt: datetime, now_iso: str) -> bool:
        """Settle a first-level ruling whose appeal window closed unappealed."""
        with _atomic_write():
            challenge = _load_challenge(challenge_id)
            if challenge is None or bool(challenge.get("final")) or not challenge.get("ruling"):
                return False
            detail = dict(challenge.get("ruling_detail") or {})
            if detail.get("appealed_by") or detail.get("finance_settled"):
                store.update_row(store.TABLE_CHALLENGES, "challenge_id", challenge_id, {"final": 1, "updated_at": now_iso})
                return False
            case = _load_case(challenge["case_id"])
            if case is None:
                return False
            service = _load_service(case["service_id"])
            reviewer = _load_service(challenge.get("reviewer_id")) if challenge.get("reviewer_id") else None
            outcome = str(challenge.get("ruling") or "")
            if outcome not in {reg.CHALLENGE_UPHELD, reg.CHALLENGE_OVERTURNED, reg.CHALLENGE_INSUFFICIENT}:
                store.update_row(store.TABLE_CHALLENGES, "challenge_id", challenge_id, {"final": 1, "updated_at": now_iso})
                return False
            self._settle_finances(
                root_challenge=challenge,
                challenge=challenge,
                case=case,
                service=service,
                reviewer=reviewer,
                outcome=outcome,
                now_iso=now_iso,
                now_dt=now_dt,
            )
            store.update_row(
                store.TABLE_CHALLENGES,
                "challenge_id",
                challenge_id,
                {"final": 1, "appeal_deadline": None, "updated_at": now_iso},
            )
            self._emit(
                "attestation.challenge_finalized",
                actor_id="system:attestation",
                payload={"challenge_id": challenge_id, "case_id": case["case_id"], "ruling": outcome, "final": True},
                now=now_dt,
            )
        return True
