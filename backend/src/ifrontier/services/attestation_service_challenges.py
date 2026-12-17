"""Attestation challenges: eligibility, deposit escrow, filing and review inputs."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping, Sequence
from uuid import uuid4

from ifrontier.services.attestation_registry import (
    AttestationConflictError,
    AttestationStateError,
    AttestationValidationError,
    ChallengeUnavailableError,
    _atomic_write,
    _case_is_readable,
    _deny,
    _digest,
    _identity_in,
    _iso,
    _load_case,
    _load_challenge,
    _load_claim,
    _load_service,
    _now,
    _parse_dt,
    same_identity,
)
from ifrontier.infra.sqlite import attestations as store
from ifrontier.services import attestation_registry as reg


class _ChallengeServiceMixin:
    """Challenge filing, validation and reads."""

    def _challenger_eligible(
        self,
        challenger: str,
        case: Mapping[str, Any],
        *,
        service: Mapping[str, Any] | None,
        reviewer: Mapping[str, Any] | None,
        eligible: Sequence[str],
    ) -> bool:
        tokens = {str(t) for t in eligible}
        if "ANY" in tokens:
            return True
        if "CLIENT_ONLY" in tokens and same_identity(challenger, case.get("client_id")):
            return True
        if "PARTIES" in tokens and _case_is_readable(challenger, case, service=service, reviewer=reviewer):
            return True
        explicit = [t for t in tokens if t not in {"ANY", "PARTIES", "CLIENT_ONLY"}]
        return _identity_in(challenger, explicit)

    @staticmethod
    def _normalize_challenge_materials(materials: Sequence[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for index, raw in enumerate(materials or []):
            if not isinstance(raw, Mapping):
                raise AttestationValidationError(f"challenge material #{index} must be an object")
            title = str(raw.get("title") or "").strip()
            if not title:
                raise AttestationValidationError(f"challenge material #{index} requires a title")
            text = str(raw.get("text") or "").strip()
            content = reg._json_mapping(raw.get("content"), name=f"challenge materials[{index}].content")
            try:
                reg._canonical({"title": title, "text": text, "content": content})
            except (TypeError, ValueError) as exc:
                raise AttestationValidationError("challenge material content must be JSON-serialisable") from exc
            visibility = str(raw.get("visibility") or reg.MATERIAL_CASE_PARTIES).strip().upper()
            if visibility not in reg.MATERIAL_VISIBILITIES:
                raise AttestationValidationError(
                    "challenge material visibility must be CASE_PARTIES, SERVICE_ONLY, REVIEWER_ONLY or PRIVATE"
                )
            readers = [reg.normalize_identity(v) for v in reg._str_list(raw.get("authorized_readers"), name="authorized_readers")]
            out.append({"title": title, "text": text, "content": content, "visibility": visibility, "authorized_readers": readers})
        return out

    def submit_challenge(
        self,
        *,
        case_id: str,
        challenger_id: str,
        grounds: str,
        request_key: str,
        claim_id: str | None = None,
        materials: Sequence[Mapping[str, Any]] | None = None,
        appeal_of: str | None = None,
        now: object | None = None,
    ) -> dict[str, Any]:
        """File a challenge (or a bounded appeal) against a statement/case.

        * Challenger eligibility comes from the accepted case terms
          (``challenge_policy.eligible``: ``ANY`` / ``PARTIES`` /
          ``CLIENT_ONLY`` / explicit identities).  Ineligible and missing cases
          get the same generic denial.
        * A challenge after the claim's ``challengeable_until`` (or, for
          no-objection cases, after the case deadline) is recorded as ``LATE``:
          no deposit is charged, no review runs, the original statement stands.
        * A statement that is no longer active, a missing-report entry, or a
          case whose terms make C final (``SELF_FINAL``) or whose reviewer is
          unavailable yields a recorded ``NO_REVIEW`` ruling at filing time; no
          deposit is charged and no adapter runs.
        * Otherwise the deposit (if any) moves from the challenger's real
          account into the case escrow, replacement materials are stored with
          ``origin=CHALLENGE``, and the case enters ``CHALLENGED``.  The actual
          review runs from ``tick`` (or an explicit ``review_challenge``), never
          inside this call.
        * Filing the same ``request_key`` with identical content is idempotent;
          reusing it with different content is a conflict.  A second distinct
          challenge beyond ``max_challenges`` is rejected before any deposit.
        """
        store.ensure_schema()
        now_dt = _now(now)
        now_iso = _iso(now_dt)
        case = _load_case(case_id)
        if case is None:
            _deny()
        service = _load_service(case["service_id"])
        reviewer = _load_service(case.get("reviewer_service_id")) if case.get("reviewer_service_id") else None
        challenger = reg.normalize_identity(challenger_id)
        rkey = str(request_key or "").strip()
        if not rkey:
            raise AttestationValidationError("request_key is required for a challenge")
        grounds_text = str(grounds or "").strip()
        if not grounds_text:
            raise AttestationValidationError("challenge grounds are required")
        if str(case.get("status")) in reg._CASE_TERMINAL_STATES:
            raise AttestationStateError(f"case in status {case['status']} no longer accepts challenges")
        policy = case.get("policy") or {}
        challenge_policy = policy.get("challenge") or {}
        mode = str(case.get("mode") or "")
        late_policy = challenge_policy.get("late_evidence") or {}
        late_evidence_track = str(late_policy.get("track") or "LATE_EVIDENCE").strip().upper()
        late_evidence_allowed = bool(late_policy.get("allow")) and mode in {
            reg.MODE_PERIODIC,
            reg.MODE_EXCEPTION,
        }
        late_evidence_deadline = case.get("close_at")
        eligible = list(challenge_policy.get("eligible") or ["PARTIES"])
        if not self._challenger_eligible(challenger, case, service=service, reviewer=reviewer, eligible=eligible):
            _deny()
        material_specs = self._normalize_challenge_materials(materials)
        digest = _digest(
            {
                "case_id": case_id,
                "challenger_id": challenger,
                "grounds": grounds_text,
                "claim_id": claim_id,
                "appeal_of": appeal_of,
                "materials": material_specs,
            }
        )
        existing_rows = store.list_rows(
            store.TABLE_CHALLENGES,
            where="case_id = ? AND request_key = ?",
            params=(case_id, rkey),
            limit=1,
        )
        if existing_rows:
            existing = reg._decode(existing_rows[0], reg._CHALLENGE_JSON)
            if str(existing.get("request_digest")) != digest:
                raise AttestationConflictError("request_key was already used for a different challenge")
            return {
                "challenge_id": existing["challenge_id"],
                "status": existing["status"],
                "ruling": existing.get("ruling"),
                "final": bool(existing.get("final")),
                "deposit_amount": float(existing.get("deposit_amount") or 0.0),
                "deposit_paid": bool(existing.get("deposit_paid")),
                "late_evidence": bool((existing.get("ruling_detail") or {}).get("late_evidence")),
                "track": (existing.get("ruling_detail") or {}).get("track"),
                "challenge": self._challenge_view(existing, case=case, service=service, reviewer=reviewer),
                "idempotent": True,
            }

        review = policy.get("review") or {}
        max_levels = int(review.get("max_review_levels") or 1)
        allow_appeal = bool(review.get("allow_appeal"))
        reviewer_id = str(review.get("reviewer_service_id") or "") or None
        if str(review.get("mode") or "").upper() == "SELF_FINAL":
            reviewer_id = None

        target_claim: dict[str, Any] | None = None
        parent: dict[str, Any] | None = None
        review_level = 1
        late = False
        late_evidence = False
        no_review_reason: str | None = None
        target_claim_id: str | None = None

        if appeal_of:
            parent = _load_challenge(appeal_of)
            if parent is None or parent["case_id"] != case_id:
                _deny()
            if not allow_appeal or parent.get("parent_challenge_id"):
                raise ChallengeUnavailableError("further appeals are not allowed (no recursive arbitration)")
            if str(parent.get("status")) not in reg.CHALLENGE_RULINGS or bool(parent.get("final")):
                raise ChallengeUnavailableError("the ruling is already final or not yet issued")
            deadline_raw = parent.get("appeal_deadline")
            if not deadline_raw or now_dt > _parse_dt(deadline_raw):
                raise ChallengeUnavailableError("the appeal window has closed")
            review_level = int(parent.get("review_level") or 1) + 1
            if review_level > max_levels:
                raise ChallengeUnavailableError("maximum review levels reached")
            target_claim_id = parent.get("claim_id")
            parent_detail = dict(parent.get("ruling_detail") or {})
            if parent_detail.get("appealed_by"):
                raise ChallengeUnavailableError("this ruling has already been appealed")
        else:
            if claim_id:
                target_claim = _load_claim(claim_id)
                if target_claim is None or target_claim["case_id"] != case_id:
                    _deny()
                target_claim_id = target_claim["claim_id"]
            elif mode == reg.MODE_NO_OBJECTION:
                target_claim = None
            else:
                raise ChallengeUnavailableError(
                    "periodic/exception challenges must reference an issued statement"
                )

        if appeal_of is None:
            if target_claim is not None:
                if mode == reg.MODE_NO_OBJECTION and target_claim.get("statement_kind") == reg.KIND_NO_OBJECTION_PASS:
                    late = True
                elif mode == reg.MODE_NO_OBJECTION and now_dt > _parse_dt(
                    case.get("challenge_deadline") or case.get("observation_end")
                ):
                    late = True
                elif str(target_claim.get("validity_status")) != reg.CLAIM_ACTIVE:
                    no_review_reason = "the challenged statement is no longer active"
                elif target_claim.get("statement_kind") == reg.KIND_MISSING_REPORT:
                    no_review_reason = "a missing-report entry is not a finding and cannot be challenged"
                else:
                    until = target_claim.get("challengeable_until")
                    if until and now_dt > _parse_dt(until):
                        # Experimental per-case responsibility/late-evidence
                        # track: a filing after the ordinary challenge window
                        # is accepted while the agreed responsibility period
                        # (case.close_at) is still open.  Otherwise it keeps
                        # the old terminal LATE semantics.
                        if (
                            late_evidence_allowed
                            and late_evidence_deadline
                            and now_dt <= _parse_dt(late_evidence_deadline)
                        ):
                            late_evidence = True
                        else:
                            late = True
            else:
                deadline_raw = case.get("challenge_deadline") or case.get("observation_end")
                if deadline_raw and now_dt > _parse_dt(deadline_raw):
                    late = True

        if appeal_of is None and no_review_reason is None and not late:
            if str(review.get("mode") or "").upper() == "SELF_FINAL":
                no_review_reason = "accepted terms make the issuing service's statement final (no independent review)"
            elif not reviewer_id:
                no_review_reason = "no independent reviewer is designated"
            else:
                rsvc = _load_service(reviewer_id)
                if rsvc is None or str(rsvc.get("status")) not in {reg.SERVICE_ACTIVE, reg.SERVICE_EXITING}:
                    no_review_reason = "independent reviewer is unavailable"
                elif same_identity(reviewer_id, case["service_id"]):
                    no_review_reason = "reviewer is not independent of the issuing service"
        if appeal_of is not None and no_review_reason is None:
            rsvc = _load_service(reviewer_id) if reviewer_id else None
            if rsvc is None or str(rsvc.get("status")) not in {reg.SERVICE_ACTIVE, reg.SERVICE_EXITING}:
                no_review_reason = "independent reviewer is unavailable for the appeal"

        if appeal_of is None and no_review_reason is None and not late:
            live_or_ruled = [
                c
                for c in self._challenge_rows_for_case(case_id)
                if str(c.get("status")) not in {reg.CHALLENGE_LATE, reg.CHALLENGE_NO_REVIEW}
                and not c.get("parent_challenge_id")
            ]
            max_challenges = int(challenge_policy.get("max_challenges") or 1)
            if len(live_or_ruled) >= max_challenges:
                raise ChallengeUnavailableError("maximum number of challenges for this case has been reached")

        challenge_id = str(uuid4())
        appeal_of_parent = appeal_of is not None

        with _atomic_write():
            # Re-check inside the transaction for concurrent idempotent replay.
            race = store.list_rows(
                store.TABLE_CHALLENGES,
                where="case_id = ? AND request_key = ?",
                params=(case_id, rkey),
                limit=1,
            )
            if race:
                existing = reg._decode(race[0], reg._CHALLENGE_JSON)
                if str(existing.get("request_digest")) != digest:
                    raise AttestationConflictError("request_key was already used for a different challenge")
                return {
                    "challenge_id": existing["challenge_id"],
                    "status": existing["status"],
                    "ruling": existing.get("ruling"),
                    "final": bool(existing.get("final")),
                    "deposit_amount": float(existing.get("deposit_amount") or 0.0),
                    "deposit_paid": bool(existing.get("deposit_paid")),
                    "late_evidence": bool((existing.get("ruling_detail") or {}).get("late_evidence")),
                    "track": (existing.get("ruling_detail") or {}).get("track"),
                    "challenge": self._challenge_view(existing, case=case, service=service, reviewer=reviewer),
                    "idempotent": True,
                }
            case = _load_case(case_id) or case
            service = _load_service(case["service_id"]) or service
            if late or no_review_reason:
                status = reg.CHALLENGE_LATE if late else reg.CHALLENGE_NO_REVIEW
                reason = (
                    "challenge filed after the challengeable deadline"
                    if late
                    else no_review_reason or "no review available"
                )
                row = {
                    "challenge_id": challenge_id,
                    "case_id": case_id,
                    "claim_id": target_claim_id,
                    "challenger_id": challenger,
                    "grounds": grounds_text,
                    "status": status,
                    "review_level": review_level,
                    "parent_challenge_id": appeal_of,
                    "reviewer_id": None,
                    "deposit_amount": 0.0,
                    "deposit_paid": 0,
                    "deposit_status": "NONE",
                    "materials_json": [],
                    "request_key": rkey,
                    "request_digest": digest,
                    "submitted_at": now_iso,
                    "accepted_at": None,
                    "review_due_at": None,
                    "ruled_at": now_iso,
                    "ruling": status,
                    "ruling_reason": reason,
                    "ruling_json": {"finance_settled": True, "referred": False},
                    "final": 1,
                    "appeal_deadline": None,
                    "created_at": now_iso,
                    "updated_at": now_iso,
                }
                store.insert_row(store.TABLE_CHALLENGES, row)
                if appeal_of_parent and parent is not None:
                    pd = dict(parent.get("ruling_detail") or {})
                    pd["appealed_by"] = challenge_id
                    pd["appeal_late_or_unavailable"] = True
                    store.update_row(
                        store.TABLE_CHALLENGES,
                        "challenge_id",
                        parent["challenge_id"],
                        {"ruling_json": pd, "final": 1, "updated_at": now_iso},
                    )
                self._emit(
                    "attestation.challenge_submitted",
                    actor_id=challenger,
                    payload={
                        "challenge_id": challenge_id,
                        "case_id": case_id,
                        "claim_id": target_claim_id,
                        "late": late,
                        "no_review": not late,
                    },
                    now=now_dt,
                )
                self._emit(
                    "attestation.challenge_ruled",
                    actor_id="system:attestation",
                    payload={
                        "challenge_id": challenge_id,
                        "case_id": case_id,
                        "ruling": status,
                        "reason": reason,
                        "final": True,
                        "deposit_paid": False,
                    },
                    now=now_dt,
                )
                stored = _load_challenge(challenge_id)
                return {
                    "challenge_id": challenge_id,
                    "status": status,
                    "ruling": status,
                    "final": True,
                    "deposit_amount": 0.0,
                    "deposit_paid": False,
                    "late_evidence": False,
                    "track": None,
                    "challenge": self._challenge_view(stored, case=case, service=service, reviewer=reviewer),
                    "idempotent": False,
                }

            # Accepted challenge: charge the real deposit into case escrow.
            deposit_amount = 0.0
            if appeal_of_parent:
                appeal_deposit = review.get("appeal_deposit")
                deposit_amount = reg._float_value(appeal_deposit, name="appeal_deposit", default=0.0)
            else:
                deposit_amount = float(challenge_policy.get("deposit") or 0.0)
            deposit_paid = False
            deposit_status = "NONE"
            if deposit_amount > 0:
                self._apply_payment(
                    payment_key=f"challenge:{challenge_id}:deposit",
                    from_account=challenger,
                    to_account=case["escrow_account"],
                    amount=deposit_amount,
                    kind="CHALLENGE_DEPOSIT",
                    case_id=case_id,
                    challenge_id=challenge_id,
                    now_iso=now_iso,
                    actor_id=challenger,
                    note="challenge deposit held in case escrow until the ruling",
                )
                deposit_paid = True
                deposit_status = "ESCROWED"
            row = {
                "challenge_id": challenge_id,
                "case_id": case_id,
                "claim_id": target_claim_id,
                "challenger_id": challenger,
                "grounds": grounds_text,
                "status": reg.CHALLENGE_OPEN,
                "review_level": review_level,
                "parent_challenge_id": appeal_of,
                "reviewer_id": reviewer_id,
                "deposit_amount": round(deposit_amount, 6),
                "deposit_paid": 1 if deposit_paid else 0,
                "deposit_status": deposit_status,
                "materials_json": [],
                "request_key": rkey,
                "request_digest": digest,
                "submitted_at": now_iso,
                "accepted_at": now_iso,
                "review_due_at": now_iso,
                "ruled_at": None,
                "ruling": None,
                "ruling_reason": (
                    "late evidence accepted within the agreed responsibility period"
                    if late_evidence
                    else None
                ),
                "ruling_json": (
                    {
                        "finance_settled": False,
                        "late_evidence": True,
                        "track": late_evidence_track,
                        "filed_after_challengeable_until": True,
                    }
                    if late_evidence
                    else {"finance_settled": False}
                ),
                "final": 0,
                "appeal_deadline": None,
                "created_at": now_iso,
                "updated_at": now_iso,
            }
            store.insert_row(store.TABLE_CHALLENGES, row)

            material_ids: list[str] = []
            for index, spec in enumerate(material_specs):
                material_id = str(uuid4())
                material_digest = _digest({"title": spec["title"], "text": spec["text"], "content": spec["content"]})
                store.insert_row(
                    store.TABLE_MATERIALS,
                    {
                        "material_id": material_id,
                        "case_id": case_id,
                        "root_material_id": material_id,
                        "version": 1,
                        "submitted_by": challenger,
                        "submitted_at": now_iso,
                        "received_at": now_iso,
                        "source": "THIRD_PARTY" if not _case_is_readable(challenger, case, service=service, reviewer=reviewer) else "CASE_PARTY",
                        "title": spec["title"],
                        "text": spec["text"],
                        "content_json": spec["content"],
                        "digest": material_digest,
                        "visibility": spec["visibility"],
                        "authorized_readers_json": spec["authorized_readers"],
                        "replaces_material_id": None,
                        "status": "ACTIVE",
                        "related_ref": f"challenge:{challenge_id}",
                        "period_index": None,
                        "request_key": f"challenge:{challenge_id}:m{index}",
                        "request_digest": None,
                        "origin": "CHALLENGE",
                        "challenge_id": challenge_id,
                    },
                )
                material_ids.append(material_id)
            if material_ids:
                store.update_row(store.TABLE_CHALLENGES, "challenge_id", challenge_id, {"materials_json": material_ids})
            if appeal_of_parent and parent is not None:
                pd = dict(parent.get("ruling_detail") or {})
                pd["appealed_by"] = challenge_id
                store.update_row(
                    store.TABLE_CHALLENGES,
                    "challenge_id",
                    parent["challenge_id"],
                    {"ruling_json": pd, "final": 1, "updated_at": now_iso},
                )
            updates: dict[str, Any] = {}
            if str(case.get("status")) not in {reg.CASE_CHALLENGED, reg.CASE_CLOSED, reg.CASE_SUPERSEDED}:
                updates["status"] = reg.CASE_CHALLENGED
                updates["status_reason"] = "challenge filed"
            if not case.get("challenged_at"):
                updates["challenged_at"] = now_iso
            if updates:
                store.update_row(store.TABLE_CASES, "case_id", case_id, updates)
            self._emit(
                "attestation.challenge_submitted",
                actor_id=challenger,
                payload={
                    "challenge_id": challenge_id,
                    "case_id": case_id,
                    "claim_id": target_claim_id,
                    "appeal_of": appeal_of,
                    "review_level": review_level,
                    "deposit_amount": deposit_amount,
                    "materials": material_ids,
                    "late_evidence": bool(late_evidence),
                    "track": late_evidence_track if late_evidence else None,
                },
                now=now_dt,
            )
            stored = _load_challenge(challenge_id)
            refreshed_case = _load_case(case_id) or case
        return {
            "challenge_id": challenge_id,
            "status": reg.CHALLENGE_OPEN,
            "ruling": None,
            "final": False,
            "deposit_amount": round(deposit_amount, 6),
            "deposit_paid": deposit_paid,
            "late_evidence": bool(late_evidence),
            "track": late_evidence_track if late_evidence else None,
            "challenge": self._challenge_view(stored, case=refreshed_case, service=service, reviewer=reviewer),
            "idempotent": False,
        }

    def get_challenge(self, observer_id: str | None = None, challenge_id: str | None = None) -> dict[str, Any]:
        """Read one challenge: its challenger and case readers may see it."""
        store.ensure_schema(readonly=True)
        challenge = _load_challenge(challenge_id)
        if challenge is None:
            _deny()
        case = _load_case(challenge["case_id"])
        if case is None:
            _deny()
        service = _load_service(case["service_id"])
        reviewer = _load_service(case.get("reviewer_service_id")) if case.get("reviewer_service_id") else None
        allowed = same_identity(observer_id, challenge.get("challenger_id")) or _case_is_readable(
            observer_id, case, service=service, reviewer=reviewer
        )
        if not allowed:
            _deny()
        return self._challenge_view(challenge, case=case, service=service, reviewer=reviewer)

    def list_challenges(self, observer_id: str | None = None, case_id: str | None = None) -> list[dict[str, Any]]:
        """List challenges for a case; only case readers may enumerate them."""
        store.ensure_schema(readonly=True)
        case = _load_case(case_id)
        if case is None:
            _deny()
        service = _load_service(case["service_id"])
        reviewer = _load_service(case.get("reviewer_service_id")) if case.get("reviewer_service_id") else None
        if not _case_is_readable(observer_id, case, service=service, reviewer=reviewer):
            _deny()
        return [
            self._challenge_view(c, case=case, service=service, reviewer=reviewer)
            for c in self._challenge_rows_for_case(case_id)
        ]

    def _resolve_challenge_target(
        self, challenge: Mapping[str, Any], claims: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any] | None:
        """Return the current active statement of the challenged chain, if any."""
        if not challenge.get("claim_id"):
            return None
        original = next((c for c in claims if c["claim_id"] == challenge["claim_id"]), None)
        if original is None:
            return None
        root = original["root_claim_id"]
        chain = sorted(
            [c for c in claims if c["root_claim_id"] == root],
            key=lambda c: (_parse_dt(c["issued_at"]), int(c.get("version") or 1)),
        )
        active = [c for c in chain if str(c.get("validity_status")) == reg.CLAIM_ACTIVE]
        return active[-1] if active else None

    def _review_materials(
        self, case: Mapping[str, Any], challenge: Mapping[str, Any], reviewer: Mapping[str, Any], now_dt: datetime
    ) -> list[dict[str, Any]]:
        reader = reviewer.get("controller_id") or reviewer.get("service_id")
        all_materials = self.materials_for_reader(case=case, reader_id=reader, as_of=now_dt)
        return [
            m
            for m in all_materials
            if str(m.get("origin") or "CASE").upper() == "CASE"
            or m.get("challenge_id") == challenge["challenge_id"]
        ]

    def _review_basis(
        self,
        *,
        reviewer: Mapping[str, Any],
        result: Mapping[str, Any],
        materials_considered: int,
        review_level: int,
    ) -> dict[str, Any]:
        return {
            "basis": "independent_review",
            "reviewer_id": reviewer.get("service_id"),
            "review_level": int(review_level),
            "adapter_id": result.get("adapter_id") or reviewer.get("adapter_id") or "",
            "materials_considered": int(materials_considered),
            "signals": list(result.get("signals") or []),
            "conflict": bool(result.get("conflict")),
            "caveat": "independent review limited to materials authorised to the reviewer under the accepted proposition",
        }
