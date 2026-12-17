"""Independent review orchestration, rulings and case closure."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Mapping, Sequence
from uuid import uuid4

from ifrontier.services.attestation_registry import (
    AttestationStateError,
    _CHALLENGE_LIVE_STATES,
    _atomic_write,
    _deny,
    _iso,
    _load_case,
    _load_challenge,
    _load_service,
    _now,
    _parse_dt,
    same_identity,
)
from ifrontier.infra.sqlite import attestations as store
from ifrontier.services import attestation_adapters as adapters
from ifrontier.services import attestation_registry as reg


class _ReviewServiceMixin:
    """Challenge review orchestration, ruling application and case closure."""

    def _apply_review_ruling(
        self,
        *,
        challenge: Mapping[str, Any],
        case: Mapping[str, Any],
        reviewer: Mapping[str, Any],
        claims: Sequence[Mapping[str, Any]],
        result: Mapping[str, Any],
        material_ids: set[str],
        materials_considered: int,
        now_dt: datetime,
        now_iso: str,
    ) -> tuple[str, dict[str, Any] | None]:
        """Decide the ruling and append a correction/opinion when warranted.

        Must be called inside an open write transaction.
        """
        conclusion = str(result["conclusion"])
        target = self._resolve_challenge_target(challenge, claims)
        evidence = [mid for mid in (result.get("basis_material_ids") or []) if mid in material_ids]
        basis = self._review_basis(
            reviewer=reviewer, result=result, materials_considered=materials_considered, review_level=int(challenge.get("review_level") or 1)
        )
        prior_detail = challenge.get("ruling_detail") or {}
        if prior_detail.get("late_evidence"):
            # Experimental per-case late-evidence/responsibility track: keep the
            # track visible on the appended statement's basis so the original
            # report and the responsibility-stage review remain distinguishable.
            basis["late_evidence"] = True
            basis["track"] = prior_detail.get("track")
            basis["filed_after_challengeable_until"] = True
        decision_key = f"review-claim:{challenge['challenge_id']}"
        common = {
            "decision_key": decision_key,
            "issued_at_iso": now_iso,
            "issued_dt": now_dt,
            "basis": basis,
            "evidence_refs": evidence,
            "issuer_id": reviewer["service_id"],
            "signer_id": f"{reviewer['service_id']}:reviewer",
            "challengeable_until": None,
        }
        if conclusion == reg.CONCLUSION_INCONCLUSIVE:
            if target is None:
                new_claim, _ = self._create_claim(
                    case,
                    statement_kind=reg.KIND_OPINION,
                    conclusion=reg.CONCLUSION_INCONCLUSIVE,
                    investigated=True,
                    period_index=None,
                    observation_start=case["observation_start"],
                    observation_end=case["observation_end"],
                    **common,
                )
                return reg.CHALLENGE_INSUFFICIENT, new_claim
            return reg.CHALLENGE_INSUFFICIENT, None
        if target is not None:
            if conclusion == target["conclusion"]:
                return reg.CHALLENGE_UPHELD, None
            new_claim, _ = self._create_claim(
                case,
                statement_kind=reg.KIND_CORRECTION,
                conclusion=conclusion,
                investigated=True,
                period_index=target.get("period_index"),
                observation_start=target["observation_start"],
                observation_end=target["observation_end"],
                supersedes_claim_id=target["claim_id"],
                corrects_claim_id=target["claim_id"],
                **common,
            )
            return reg.CHALLENGE_OVERTURNED, new_claim
        # No pre-existing statement (no-objection case): the reviewer's
        # conclusion becomes the investigated statement.
        new_claim, _ = self._create_claim(
            case,
            statement_kind=reg.KIND_OPINION,
            conclusion=conclusion,
            investigated=True,
            period_index=None,
            observation_start=case["observation_start"],
            observation_end=case["observation_end"],
            **common,
        )
        ruling = reg.CHALLENGE_UPHELD if conclusion == reg.CONCLUSION_NOT_FOUND else reg.CHALLENGE_OVERTURNED
        return ruling, new_claim

    def _root_challenge(self, challenge: Mapping[str, Any]) -> dict[str, Any]:
        current = challenge
        seen: set[str] = set()
        while current.get("parent_challenge_id") and current["challenge_id"] not in seen:
            seen.add(current["challenge_id"])
            parent = _load_challenge(current["parent_challenge_id"])
            if parent is None:
                break
            current = parent
        return current

    def _overall_outcome_for_appeal(
        self, *, challenge: Mapping[str, Any], claims: Sequence[Mapping[str, Any]]
    ) -> str:
        """Final economic outcome after an appeal, measured against the baseline.

        Baseline = the root statement that existed before any challenge-driven
        review.  If the final active conclusion equals the baseline conclusion
        the challenge ultimately failed (``UPHELD``); if it differs, the
        statement was overturned (``OVERTURNED``); INCONCLUSIVE maps to
        ``INSUFFICIENT_MATERIAL``.  For no-objection cases there is no baseline:
        NOT_FOUND means the challenge failed, anything else means it succeeded.
        """
        target = self._resolve_challenge_target(challenge, claims)
        if target is None:
            return reg.CHALLENGE_INSUFFICIENT
        root_id = target["root_claim_id"]
        chain = [c for c in claims if c["root_claim_id"] == root_id]
        baseline = None
        for claim in sorted(chain, key=lambda c: (_parse_dt(c["issued_at"]), int(c.get("version") or 1))):
            if claim["claim_id"] == claim["root_claim_id"] and not str(claim.get("decision_key") or "").startswith("review-claim:"):
                baseline = claim
                break
        final_conclusion = target["conclusion"]
        if final_conclusion == reg.CONCLUSION_INCONCLUSIVE and (baseline is None or baseline["conclusion"] != reg.CONCLUSION_INCONCLUSIVE):
            return reg.CHALLENGE_INSUFFICIENT
        if baseline is None:
            return reg.CHALLENGE_UPHELD if final_conclusion == reg.CONCLUSION_NOT_FOUND else reg.CHALLENGE_OVERTURNED
        return reg.CHALLENGE_UPHELD if final_conclusion == baseline["conclusion"] else reg.CHALLENGE_OVERTURNED

    def review_challenge(
        self, challenge_id: str, *, actor_id: str | None = None, now: object | None = None
    ) -> dict[str, Any]:
        """Run the independent review for an accepted challenge (retry-safe).

        The adapter decision is persisted before any ruling/statement/payment
        transaction; a failure leaves the challenge ``UNDER_REVIEW`` with no
        ruling and no fabricated conclusion, and the next tick retries.  The
        finalisation transaction issues the correction/opinion, records the
        ruling and executes the real settlement exactly once (guarded by
        ``finance_settled`` and stable payment keys).

        For no-objection cases the review only runs at/after the challenge
        deadline.  An explicit ``actor_id`` must be the reviewer service's
        operator/controller; ``tick`` calls it as a trusted system action.
        """
        store.ensure_schema()
        now_dt = _now(now)
        now_iso = _iso(now_dt)
        challenge = _load_challenge(challenge_id)
        if challenge is None:
            _deny()
        case = _load_case(challenge["case_id"])
        if case is None:
            _deny()
        service = _load_service(case["service_id"])
        reviewer = _load_service(challenge.get("reviewer_id")) if challenge.get("reviewer_id") else None
        if actor_id is not None:
            allowed = reviewer is not None and (
                self._service_operator(actor_id, reviewer) or same_identity(actor_id, reviewer.get("service_id"))
            )
            if not allowed:
                _deny()
        if str(challenge.get("status")) not in _CHALLENGE_LIVE_STATES:
            return {
                "challenge_id": challenge_id,
                "status": challenge.get("status"),
                "ruling": challenge.get("ruling"),
                "final": bool(challenge.get("final")),
                "claim_id": None,
                "idempotent": True,
                "pending": False,
                "challenge": self._challenge_view(challenge, case=case, service=service, reviewer=reviewer),
            }
        if str(case.get("mode") or "") == reg.MODE_NO_OBJECTION:
            deadline_raw = case.get("challenge_deadline")
            if deadline_raw and now_dt < _parse_dt(deadline_raw):
                raise AttestationStateError("no-objection challenges are reviewed at the challenge deadline")
        review_policy = (case.get("policy") or {}).get("review") or {}
        review_mode = str(review_policy.get("mode") or "INDEPENDENT").upper()
        if review_mode == "SELF_FINAL" or challenge.get("reviewer_id") is None:
            with _atomic_write():
                current = _load_challenge(challenge_id)
                if current is None or str(current.get("status")) not in _CHALLENGE_LIVE_STATES:
                    return {"challenge_id": challenge_id, "status": (current or {}).get("status"), "ruling": (current or {}).get("ruling"), "final": bool((current or {}).get("final")), "claim_id": None, "idempotent": True, "pending": False}
                return self._rule_no_review(
                    challenge=current, case=case, service=service, reviewer=reviewer,
                    reason="accepted terms make the issuing service's statement final (SELF_FINAL)",
                    now_dt=now_dt, now_iso=now_iso,
                )
        if reviewer is None or str(reviewer.get("status")) not in {reg.SERVICE_ACTIVE, reg.SERVICE_EXITING}:
            with _atomic_write():
                current = _load_challenge(challenge_id)
                if current is None or str(current.get("status")) not in _CHALLENGE_LIVE_STATES:
                    return {"challenge_id": challenge_id, "status": (current or {}).get("status"), "ruling": (current or {}).get("ruling"), "final": bool((current or {}).get("final")), "claim_id": None, "idempotent": True, "pending": False}
                return self._rule_no_review(
                    challenge=current, case=case, service=service, reviewer=None,
                    reason="independent reviewer is unavailable",
                    now_dt=now_dt, now_iso=now_iso,
                )

        claims = self._claim_rows_for_case(case["case_id"])
        target = self._resolve_challenge_target(challenge, claims)
        materials = self._review_materials(case, challenge, reviewer, now_dt)
        challenge_material_ids = [m["material_id"] for m in materials if m.get("challenge_id") == challenge_id]
        challenge_input = {
            "challenge_id": challenge_id,
            "grounds": str(challenge.get("grounds") or ""),
            "original_claim_id": target["claim_id"] if target else (challenge.get("claim_id") or None),
            "original_conclusion": target["conclusion"] if target else None,
            "original_statement_kind": target["statement_kind"] if target else None,
            "review_level": int(challenge.get("review_level") or 1),
            "is_appeal": bool(challenge.get("parent_challenge_id")),
            "materials": challenge_material_ids,
        }
        decision_key = f"review:{challenge_id}"
        outcome = self._decide(
            decision_key=decision_key,
            case=case,
            decision_type="REVIEW",
            period_index=target.get("period_index") if target else None,
            material_round=int(case.get("material_requests") or 0),
            adapter_id=str(reviewer.get("adapter_id") or adapters.ADAPTER_OFFLINE_DETERMINISTIC),
            materials=materials,
            challenge=challenge_input,
            now_dt=now_dt,
            reviewer=reviewer,
            observation_start=target.get("observation_start") if target else None,
            observation_end=target.get("observation_end") if target else None,
        )
        if outcome["status"] != "READY":
            close_at_raw = case.get("close_at")
            close_at = _parse_dt(close_at_raw) if close_at_raw else None
            if close_at is not None and now_dt > close_at:
                with _atomic_write():
                    current = _load_challenge(challenge_id)
                    if current is None or str(current.get("status")) not in _CHALLENGE_LIVE_STATES:
                        return {"challenge_id": challenge_id, "status": (current or {}).get("status"), "ruling": (current or {}).get("ruling"), "final": bool((current or {}).get("final")), "claim_id": None, "idempotent": True, "pending": False}
                    return self._rule_no_review(
                        challenge=current, case=case, service=service, reviewer=reviewer,
                        reason=f"review adapter failure before close: {outcome.get('error') or 'unknown'}",
                        now_dt=now_dt, now_iso=now_iso,
                    )
            with _atomic_write():
                current = _load_challenge(challenge_id)
                if current is not None and str(current.get("status")) == reg.CHALLENGE_OPEN:
                    store.update_row(
                        store.TABLE_CHALLENGES,
                        "challenge_id",
                        challenge_id,
                        {"status": reg.CHALLENGE_UNDER_REVIEW, "updated_at": now_iso},
                    )
            return {
                "challenge_id": challenge_id,
                "status": reg.CHALLENGE_UNDER_REVIEW,
                "ruling": None,
                "final": False,
                "claim_id": None,
                "idempotent": False,
                "pending": True,
                "error": outcome.get("error"),
            }

        result = outcome["result"]
        now_iso = _iso(now_dt)
        with _atomic_write():
            current = _load_challenge(challenge_id)
            if current is None:
                _deny()
            if str(current.get("status")) not in _CHALLENGE_LIVE_STATES:
                return {
                    "challenge_id": challenge_id,
                    "status": current.get("status"),
                    "ruling": current.get("ruling"),
                    "final": bool(current.get("final")),
                    "claim_id": None,
                    "idempotent": True,
                    "pending": False,
                    "challenge": self._challenge_view(current, case=case, service=service, reviewer=reviewer),
                }
            case = _load_case(case["case_id"]) or case
            service = _load_service(case["service_id"]) or service
            reviewer = _load_service(current.get("reviewer_id")) or reviewer
            claims = self._claim_rows_for_case(case["case_id"])
            material_ids = set(outcome.get("material_ids") or [])
            ruling, new_claim = self._apply_review_ruling(
                challenge=current,
                case=case,
                reviewer=reviewer,
                claims=claims,
                result=result,
                material_ids=material_ids,
                materials_considered=int(outcome.get("materials_considered") or len(material_ids)),
                now_dt=now_dt,
                now_iso=now_iso,
            )
            allow_appeal = bool(review_policy.get("allow_appeal"))
            max_levels = int(review_policy.get("max_review_levels") or 1)
            is_appeal_or_max = bool(current.get("parent_challenge_id")) or int(current.get("review_level") or 1) >= max_levels
            if allow_appeal and not is_appeal_or_max:
                final = False
                appeal_window = int(review_policy.get("appeal_window_seconds") or 0)
                appeal_deadline = _iso(now_dt + timedelta(seconds=float(appeal_window)))
            else:
                final = True
                appeal_deadline = None
            detail = {
                "finance_settled": False,
                "conclusion": result["conclusion"],
                "ruling": ruling,
                "new_claim_id": new_claim["claim_id"] if new_claim else None,
                "review_level": int(current.get("review_level") or 1),
                "appeal_deadline": appeal_deadline,
                "signals": list(result.get("signals") or []),
                "materials_considered": int(outcome.get("materials_considered") or len(material_ids)),
                "original_conclusion": target["conclusion"] if target else None,
                "replacement_claim": new_claim is not None,
            }
            prior_detail = current.get("ruling_detail") or {}
            if prior_detail.get("late_evidence"):
                detail["late_evidence"] = True
                detail["track"] = prior_detail.get("track")
                detail["filed_after_challengeable_until"] = True
            store.update_row(
                store.TABLE_CHALLENGES,
                "challenge_id",
                challenge_id,
                {
                    "status": ruling,
                    "ruling": ruling,
                    "ruling_reason": str(result.get("reason") or ""),
                    "ruled_at": now_iso,
                    "final": 1 if final else 0,
                    "appeal_deadline": appeal_deadline,
                    "ruling_json": detail,
                    "updated_at": now_iso,
                },
            )
            review_id = str(uuid4())
            store.insert_row(
                store.TABLE_REVIEWS,
                {
                    "review_id": review_id,
                    "challenge_id": challenge_id,
                    "case_id": case["case_id"],
                    "claim_id": target["claim_id"] if target else current.get("claim_id"),
                    "review_level": int(current.get("review_level") or 1),
                    "reviewer_id": reviewer["service_id"],
                    "decision_key": decision_key,
                    "outcome": ruling,
                    "new_conclusion": result["conclusion"] if new_claim else None,
                    "reason": str(result.get("reason") or ""),
                    "adapter_call_id": outcome.get("adapter_call_id"),
                    "reviewed_at": now_iso,
                    "basis_json": {
                        "basis": "independent_review",
                        "conclusion": result["conclusion"],
                        "signals": list(result.get("signals") or []),
                        "materials_considered": int(outcome.get("materials_considered") or len(material_ids)),
                        "adapter_id": result.get("adapter_id") or reviewer.get("adapter_id"),
                    },
                    "final": 1 if final else 0,
                },
            )
            if str(case.get("status")) not in reg._CASE_TERMINAL_STATES:
                store.update_row(
                    store.TABLE_CASES,
                    "case_id",
                    case["case_id"],
                    {"status": reg.CASE_ISSUED, "status_reason": f"review ruling: {ruling}"},
                )
            self._emit(
                "attestation.challenge_ruled",
                actor_id=reviewer["service_id"],
                payload={
                    "challenge_id": challenge_id,
                    "case_id": case["case_id"],
                    "ruling": ruling,
                    "conclusion": result["conclusion"],
                    "new_claim_id": new_claim["claim_id"] if new_claim else None,
                    "final": final,
                    "review_level": int(current.get("review_level") or 1),
                    "appeal_deadline": appeal_deadline,
                },
                now=now_dt,
            )
            finance = None
            if final:
                finance_outcome = ruling
                if current.get("parent_challenge_id"):
                    finance_outcome = self._overall_outcome_for_appeal(
                        challenge=current, claims=self._claim_rows_for_case(case["case_id"])
                    )
                # Reload the freshly written ruling detail (new_claim_id,
                # conclusion, late-evidence track, ...) before settlement; the
                # in-memory ``current`` predates the detail write above and
                # would otherwise overwrite those audit fields in ruling_json.
                root = self._root_challenge(_load_challenge(challenge_id) or current)
                finance = self._settle_finances(
                    root_challenge=root,
                    challenge=current,
                    case=case,
                    service=service,
                    reviewer=reviewer,
                    outcome=finance_outcome,
                    now_iso=now_iso,
                    now_dt=now_dt,
                )
                store.update_row(
                    store.TABLE_CHALLENGES,
                    "challenge_id",
                    challenge_id,
                    {"final": 1, "appeal_deadline": None, "updated_at": now_iso},
                )
            stored = _load_challenge(challenge_id)
            refreshed_case = _load_case(case["case_id"]) or case
        return {
            "challenge_id": challenge_id,
            "status": ruling,
            "ruling": ruling,
            "final": final,
            "claim_id": new_claim["claim_id"] if new_claim else None,
            "idempotent": False,
            "pending": False,
            "finance": finance,
            "challenge": self._challenge_view(stored, case=refreshed_case, service=service, reviewer=reviewer),
        }

    def _maybe_close_case(self, case_id: str, now_dt: datetime, now_iso: str, report: dict[str, Any]) -> None:
        """Close a case once its responsibility/close time has strictly passed.

        Preconditions: no live/deferred challenge; no awaiting material or
        service state; periodic periods all recorded; exception triggers and
        no-objection deadlines have reached a recorded outcome.  Closing
        refunds any still-escrowed fee (e.g. after only missing reports or an
        incomplete procedure) and releases any unused guarantee reservation.
        """
        case = _load_case(case_id)
        if case is None or str(case.get("status")) in reg._CASE_TERMINAL_STATES:
            return
        close_at_raw = case.get("close_at")
        if not close_at_raw or now_dt <= _parse_dt(close_at_raw):
            return
        status = str(case.get("status"))
        if status == reg.CASE_AWAITING_MATERIAL:
            wait = case.get("material_wait_until")
            if wait and now_dt < _parse_dt(wait):
                return
        challenges = self._challenge_rows_for_case(case_id)
        if any(str(c.get("status")) in _CHALLENGE_LIVE_STATES for c in challenges):
            return
        for challenge in challenges:
            if (
                str(challenge.get("status")) in reg.CHALLENGE_RULINGS
                and not bool(challenge.get("final"))
                and not (challenge.get("ruling_detail") or {}).get("appealed_by")
            ):
                deadline_raw = challenge.get("appeal_deadline") or challenge.get("ruled_at")
                if deadline_raw and now_dt <= _parse_dt(deadline_raw):
                    return
        claims = self._claim_rows_for_case(case_id)
        mode = str(case.get("mode") or "")
        if mode == reg.MODE_PERIODIC:
            interval = int(case.get("report_interval_seconds") or 0)
            total = int(case.get("periods_total") or 0)
            if interval > 0 and total > 0:
                obs_start = _parse_dt(case["observation_start"])
                obs_end = _parse_dt(case["observation_end"])
                for p in range(total):
                    p_end = min(obs_start + timedelta(seconds=float((p + 1) * interval)), obs_end)
                    if p_end > now_dt:
                        break
                    if self._root_for_period(case_id, p) is None:
                        return
        elif mode == reg.MODE_EXCEPTION:
            if case.get("triggered_at") and self._root_claim_for_case(case_id) is None:
                return
        else:
            deadline_raw = case.get("challenge_deadline") or case.get("observation_end")
            if deadline_raw and now_dt >= _parse_dt(deadline_raw) and self._root_claim_for_case(case_id) is None:
                return

        with _atomic_write():
            current = _load_case(case_id)
            if current is None or str(current.get("status")) in reg._CASE_TERMINAL_STATES:
                return
            self._refund_fee(current, now_iso=now_iso, actor_id="system:attestation")
            reservation = self._reservation_for(ref_kind="CASE", ref_id=case_id)
            if reservation is not None and str(reservation.get("status")) == reg.RESERVATION_ACTIVE:
                self._close_reservation(reservation["reservation_id"], consumed=0.0, now_iso=now_iso, note="case closed without payout")
                store.update_row(store.TABLE_CASES, "case_id", case_id, {"guarantee_reserved": 0.0})
            reason = "responsibility period ended; case closed"
            if mode == reg.MODE_EXCEPTION and not current.get("triggered_at"):
                reason = "observation window ended without an exception trigger; case closed"
            store.update_row(
                store.TABLE_CASES,
                "case_id",
                case_id,
                {"status": reg.CASE_CLOSED, "status_reason": reason, "closed_at": now_iso},
            )
            self._emit(
                "attestation.case_closed",
                actor_id="system:attestation",
                payload={"case_id": case_id, "reason": reason},
                now=now_dt,
            )
        report["cases_closed"].append({"case_id": case_id, "reason": reason})
