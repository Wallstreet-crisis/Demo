"""Attestation scheduler: tick, mode reports, exception triggers and no-objection passes."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Mapping

from ifrontier.services.attestation_registry import (
    _CHALLENGE_LIVE_STATES,
    _atomic_write,
    _iso,
    _load_case,
    _load_service,
    _now,
    _parse_dt,
)
from ifrontier.infra.sqlite import attestations as store
from ifrontier.services import attestation_adapters as adapters
from ifrontier.services import attestation_registry as reg


class _SchedulingMixin:
    """Idempotent tick and mode-specific report/exception/no-objection scheduling."""

    def tick(self, *, now: object | None = None) -> dict[str, Any]:
        """Process due reports, deadlines, challenges and closures at ``now``.

        Supports explicit economic time (tests/schedulers pass ``now``).
        Repeated ticks are idempotent: already-issued statements, paid fees and
        ruled challenges are skipped by persisted keys; an idle tick makes zero
        adapter calls.  There is no global lock and no database copy: each case
        performs short read/write transactions keyed by deterministic decision
        and payment identities.
        """
        store.ensure_schema()
        now_dt = _now(now)
        now_iso = _iso(now_dt)
        start_calls = self.adapter_call_count()
        report: dict[str, Any] = {
            "now": now_iso,
            "reports_issued": [],
            "exception_reports": [],
            "missing_reports": [],
            "no_objection_passes": [],
            "incomplete_records": [],
            "challenges_reviewed": [],
            "challenges_finalized": [],
            "material_requests": [],
            "cases_closed": [],
            "errors": [],
        }
        rows = store.list_rows(store.TABLE_CASES, order_by="created_at ASC, rowid ASC")
        for row in rows:
            case = reg._decode(row, reg._CASE_JSON)
            if str(case.get("status")) in reg._CASE_TERMINAL_STATES:
                continue
            try:
                self._tick_case(case, now_dt, now_iso, report)
            except Exception as exc:  # noqa: BLE001 - a broken case must not block others
                report["errors"].append({"case_id": case["case_id"], "error": f"{type(exc).__name__}: {exc}"})
        report["adapter_calls"] = self.adapter_call_count() - start_calls
        return report

    def _tick_case(self, case: dict[str, Any], now_dt: datetime, now_iso: str, report: dict[str, Any]) -> None:
        case_id = case["case_id"]
        self._tick_challenges(case, now_dt, now_iso, report)
        case = _load_case(case_id)
        if case is None or str(case.get("status")) in reg._CASE_TERMINAL_STATES:
            return
        service = _load_service(case["service_id"])
        if service is None:
            return
        mode = str(case.get("mode") or "")
        if mode == reg.MODE_PERIODIC:
            self._tick_periodic(case, service, now_dt, now_iso, report)
        elif mode == reg.MODE_EXCEPTION:
            self._tick_exception(case, service, now_dt, now_iso, report)
        else:
            self._tick_no_objection(case, service, now_dt, now_iso, report)
        self._maybe_close_case(case_id, now_dt, now_iso, report)

    def _tick_challenges(self, case: Mapping[str, Any], now_dt: datetime, now_iso: str, report: dict[str, Any]) -> None:
        case_id = case["case_id"]
        mode = str(case.get("mode") or "")
        challenges = self._challenge_rows_for_case(case_id)
        if mode == reg.MODE_NO_OBJECTION:
            deadline_raw = case.get("challenge_deadline")
            deadline = _parse_dt(deadline_raw) if deadline_raw else _parse_dt(case["observation_end"])
            review_allowed = now_dt >= deadline
        else:
            review_allowed = True
        for challenge in challenges:
            if str(challenge.get("status")) not in _CHALLENGE_LIVE_STATES or not review_allowed:
                continue
            try:
                result = self.review_challenge(challenge["challenge_id"], now=now_dt)
                if not result.get("idempotent") and not result.get("pending"):
                    report["challenges_reviewed"].append(
                        {
                            "case_id": case_id,
                            "challenge_id": result["challenge_id"],
                            "ruling": result.get("ruling"),
                            "claim_id": result.get("claim_id"),
                        }
                    )
            except Exception as exc:  # noqa: BLE001
                report["errors"].append(
                    {"case_id": case_id, "challenge_id": challenge["challenge_id"], "error": f"{type(exc).__name__}: {exc}"}
                )
        # Finish deferred financial settlements (first-level ruling with an open
        # appeal window that was not appealed, or an exhausted appeal).
        for challenge in self._challenge_rows_for_case(case_id):
            if str(challenge.get("status")) not in reg.CHALLENGE_RULINGS or not challenge.get("ruling"):
                continue
            if bool(challenge.get("final")):
                continue
            detail = challenge.get("ruling_detail") or {}
            if detail.get("appealed_by"):
                continue
            deadline_raw = challenge.get("appeal_deadline") or challenge.get("ruled_at")
            if deadline_raw and now_dt < _parse_dt(deadline_raw):
                continue
            try:
                finalized = self._finalize_deferred_challenge(challenge["challenge_id"], now_dt, now_iso)
                if finalized:
                    report["challenges_finalized"].append(
                        {"case_id": case_id, "challenge_id": challenge["challenge_id"], "ruling": challenge.get("ruling")}
                    )
            except Exception as exc:  # noqa: BLE001
                report["errors"].append(
                    {"case_id": case_id, "challenge_id": challenge["challenge_id"], "error": f"{type(exc).__name__}: {exc}"}
                )

    def _root_claim_for_case(self, case_id: str) -> dict[str, Any] | None:
        for claim in self._claim_rows_for_case(case_id):
            if claim["root_claim_id"] == claim["claim_id"]:
                return claim
        return None

    def _root_for_period(self, case_id: str, period_index: int) -> dict[str, Any] | None:
        for claim in self._claim_rows_for_case(case_id):
            if (
                claim["root_claim_id"] == claim["claim_id"]
                and claim.get("period_index") == period_index
                and claim.get("statement_kind") in {reg.KIND_PERIOD_REPORT, reg.KIND_MISSING_REPORT}
            ):
                return claim
        return None

    def _service_materials(self, case: Mapping[str, Any], service: Mapping[str, Any], now_dt: datetime) -> list[dict[str, Any]]:
        reader = service.get("controller_id") or service.get("service_id")
        return self.materials_for_reader(case=case, reader_id=reader, as_of=now_dt, origins={"CASE"})

    def _set_case_status(
        self, case_id: str, status: str, reason: str | None, now_dt: datetime
    ) -> None:
        with _atomic_write():
            case = _load_case(case_id)
            if case is None or str(case.get("status")) in reg._CASE_TERMINAL_STATES:
                return
            if str(case.get("status")) == status:
                return
            # ``attestation_cases`` has no ``updated_at`` column: its lifecycle
            # timestamps are explicit (opened_at/issued_at/challenged_at/closed_at).
            store.update_row(
                store.TABLE_CASES,
                "case_id",
                case_id,
                {"status": status, "status_reason": reason},
            )
            self._emit(
                "attestation.case_status_changed",
                actor_id=case["service_id"],
                payload={"case_id": case_id, "status": status, "reason": reason},
                now=now_dt,
            )

    def _begin_material_request(
        self,
        case: Mapping[str, Any],
        service: Mapping[str, Any],
        *,
        message: str,
        now_dt: datetime,
        now_iso: str,
        report: dict[str, Any],
    ) -> None:
        case_id = case["case_id"]
        policy = case.get("policy") or {}
        wait_seconds = int(policy.get("material_wait_seconds") or reg._DEFAULT_MATERIAL_WAIT)
        wait_until = _iso(now_dt + timedelta(seconds=max(0, wait_seconds)))
        with _atomic_write():
            current = _load_case(case_id) or case
            store.update_row(
                store.TABLE_CASES,
                "case_id",
                case_id,
                {
                    "status": reg.CASE_AWAITING_MATERIAL,
                    "status_reason": str(message or "materials requested"),
                    "material_requests": int(current.get("material_requests") or 0) + 1,
                    "material_requested_at": now_iso,
                    "material_wait_until": wait_until,
                },
            )
            self._emit(
                "attestation.material_requested",
                actor_id=service["service_id"],
                payload={"case_id": case_id, "message": str(message or ""), "wait_until": wait_until},
                now=now_dt,
            )
        report.setdefault("material_requests", []).append(
            {"case_id": case_id, "wait_until": wait_until, "message": str(message or "")}
        )

    def _evidence_basis(self, *, result: Mapping[str, Any], action: str, materials_considered: int) -> dict[str, Any]:
        """Public-safe basis; never includes working-paper ids or contents."""
        return {
            "basis": "material_review",
            "action": action,
            "adapter_id": result.get("adapter_id") or "",
            "materials_considered": int(materials_considered),
            "signals": list(result.get("signals") or []),
            "conflict": bool(result.get("conflict")),
            "investigated": bool(result.get("investigated", True)),
            "caveat": "deterministic offline review limited to authorised materials and the accepted proposition scope",
        }

    def _issue_decision_claim(
        self,
        *,
        case: Mapping[str, Any],
        service: Mapping[str, Any],
        outcome: Mapping[str, Any],
        decision_key: str,
        statement_kind: str,
        period_index: int | None,
        observation_start: str,
        observation_end: str,
        report_key: str,
        report: dict[str, Any],
        now_dt: datetime,
        now_iso: str,
        challengeable_until: str | None,
    ) -> dict[str, Any]:
        result = outcome["result"]
        allowed = set(outcome.get("material_ids") or [])
        refs = [mid for mid in (result.get("basis_material_ids") or []) if mid in allowed]
        basis = self._evidence_basis(
            result=result, action=str(case.get("mode") or ""), materials_considered=int(outcome.get("materials_considered") or len(allowed))
        )
        with _atomic_write():
            claim, idempotent = self._create_claim(
                case,
                decision_key=decision_key,
                statement_kind=statement_kind,
                conclusion=result["conclusion"],
                issued_at_iso=now_iso,
                issued_dt=now_dt,
                investigated=True,
                period_index=period_index,
                observation_start=observation_start,
                observation_end=observation_end,
                basis=basis,
                evidence_refs=refs,
                signer_id=f"{case['service_id']}:officer",
                decision_id=str(outcome.get("decision_id") or ""),
                challengeable_until=challengeable_until,
            )
            self._mark_decision_committed(decision_key, claim["claim_id"], now_iso)
        if not idempotent:
            report.setdefault(report_key, []).append(
                {
                    "case_id": case["case_id"],
                    "period_index": period_index,
                    "claim_id": claim["claim_id"],
                    "conclusion": claim["conclusion"],
                    "decision_key": decision_key,
                }
            )
        return claim

    def _issue_missing_report(
        self,
        *,
        case: Mapping[str, Any],
        service: Mapping[str, Any],
        period_index: int,
        period_start: datetime,
        period_end: datetime,
        now_dt: datetime,
        now_iso: str,
        reason: str,
        report: dict[str, Any],
    ) -> None:
        decision_key = f"missing:{case['case_id']}:{period_index}"
        basis = {
            "basis": "report_not_delivered",
            "period_index": period_index,
            "reason": str(reason or "not delivered"),
            "caveat": "a missing report is not a finding about the subject and does not assert that no violation occurred",
        }
        with _atomic_write():
            claim, idempotent = self._create_claim(
                case,
                decision_key=decision_key,
                statement_kind=reg.KIND_MISSING_REPORT,
                conclusion=reg.CONCLUSION_NO_REPORT,
                issued_at_iso=now_iso,
                issued_dt=now_dt,
                investigated=False,
                period_index=period_index,
                observation_start=_iso(period_start),
                observation_end=_iso(period_end),
                basis=basis,
                evidence_refs=[],
                signer_id=f"{case['service_id']}:officer",
                challengeable_until=None,
            )
            current = _load_case(case["case_id"]) or case
            if str(service.get("status")) not in {reg.SERVICE_ACTIVE, reg.SERVICE_EXITING} and str(current.get("status")) not in reg._CASE_TERMINAL_STATES:
                store.update_row(
                    store.TABLE_CASES,
                    "case_id",
                    case["case_id"],
                    {"status": reg.CASE_AWAITING_SERVICE, "status_reason": f"service {service.get('status')}; missing report recorded"},
                )
        if not idempotent:
            report["missing_reports"].append(
                {
                    "case_id": case["case_id"],
                    "period_index": period_index,
                    "claim_id": claim["claim_id"],
                    "reason": str(reason or ""),
                }
            )

    def _issue_incomplete(
        self,
        *,
        case: Mapping[str, Any],
        service: Mapping[str, Any],
        decision_key: str,
        reason: str,
        report_key: str,
        report: dict[str, Any],
        now_dt: datetime,
        now_iso: str,
        observation_start: str | None = None,
        observation_end: str | None = None,
    ) -> dict[str, Any]:
        """Procedural ``INCOMPLETE`` record (no investigation, no finding)."""
        basis = {
            "basis": "procedure_incomplete",
            "reason": str(reason or "procedure did not reach a determination"),
            "investigated": False,
            "caveat": "procedural record only; it is neither a finding of violation nor a finding of compliance",
        }
        with _atomic_write():
            claim, idempotent = self._create_claim(
                case,
                decision_key=decision_key,
                statement_kind=reg.KIND_OPINION,
                conclusion=reg.CONCLUSION_INCOMPLETE,
                issued_at_iso=now_iso,
                issued_dt=now_dt,
                investigated=False,
                period_index=None,
                observation_start=observation_start or case["observation_start"],
                observation_end=observation_end or case["observation_end"],
                basis=basis,
                evidence_refs=[],
                signer_id=f"{case['service_id']}:officer",
                challengeable_until=None,
            )
        if not idempotent:
            report.setdefault(report_key, []).append(
                {"case_id": case["case_id"], "claim_id": claim["claim_id"], "conclusion": claim["conclusion"], "reason": str(reason or "")}
            )
        return claim

    def _tick_periodic(
        self, case: dict[str, Any], service: dict[str, Any], now_dt: datetime, now_iso: str, report: dict[str, Any]
    ) -> None:
        """Emit due period reports (or MISSING_REPORT) in half-open periods.

        Period ``p`` covers ``[obs_start + p*interval, min(obs_start + (p+1)*interval, obs_end))``
        and becomes due at its end.  A period is never reported before its own
        end (no future facts), and a future period is never referenced early.
        """
        case_id = case["case_id"]
        if str(case.get("status")) == reg.CASE_AWAITING_MATERIAL:
            wait = case.get("material_wait_until")
            if wait and now_dt < _parse_dt(wait):
                return
            self._set_case_status(case_id, reg.CASE_UNDER_REVIEW, "material wait elapsed", now_dt)
            case = _load_case(case_id)
        interval = int(case.get("report_interval_seconds") or 0)
        total = int(case.get("periods_total") or 0)
        if interval <= 0 or total <= 0:
            return
        obs_start = _parse_dt(case["observation_start"])
        obs_end = _parse_dt(case["observation_end"])
        policy = case.get("policy") or {}
        report_policy = policy.get("report") or {}
        grace = int(report_policy.get("grace_seconds", case.get("report_grace_seconds") or 0) or 0)
        miss_after = int(report_policy.get("miss_after_seconds", case.get("report_miss_after_seconds") or 0) or 0)
        window = int(case.get("challenge_window_seconds") or 0)
        for p in range(total):
            p_start = obs_start + timedelta(seconds=float(p * interval))
            p_end = min(obs_start + timedelta(seconds=float((p + 1) * interval)), obs_end)
            if p_end > now_dt:
                break
            if self._root_for_period(case_id, p) is not None:
                continue
            if now_dt < p_end + timedelta(seconds=float(grace)):
                continue
            service = _load_service(case["service_id"]) or service
            if str(service.get("status")) in {reg.SERVICE_TERMINATED, reg.SERVICE_SUSPENDED}:
                self._issue_missing_report(
                    case=case, service=service, period_index=p, period_start=p_start, period_end=p_end,
                    now_dt=now_dt, now_iso=now_iso,
                    reason=f"service status {service.get('status')}",
                    report=report,
                )
                case = _load_case(case_id) or case
                continue
            material_round = int(case.get("material_requests") or 0)
            decision_key = f"report:{case_id}:{p}:r{material_round}"
            materials = self._service_materials(case, service, now_dt)
            outcome = self._decide(
                decision_key=decision_key,
                case=case,
                decision_type="REPORT",
                period_index=p,
                material_round=material_round,
                adapter_id=str(case.get("adapter_id") or service.get("adapter_id") or adapters.ADAPTER_OFFLINE_DETERMINISTIC),
                materials=materials,
                challenge=None,
                now_dt=now_dt,
                observation_start=_iso(p_start),
                observation_end=_iso(p_end),
            )
            if outcome["status"] != "READY":
                if now_dt >= p_end + timedelta(seconds=float(grace + miss_after)):
                    self._issue_missing_report(
                        case=case, service=service, period_index=p, period_start=p_start, period_end=p_end,
                        now_dt=now_dt, now_iso=now_iso,
                        reason=f"adapter failure before the miss deadline: {outcome.get('error') or 'unknown'}",
                        report=report,
                    )
                    case = _load_case(case_id) or case
                continue
            result = outcome["result"]
            limit = int(policy.get("material_request_limit") or 0)
            if result.get("request_more") and material_round < limit:
                self._begin_material_request(
                    case, service,
                    message=f"report period {p}: {result.get('reason') or 'supplement requested'}",
                    now_dt=now_dt, now_iso=now_iso, report=report,
                )
                return
            challengeable_until = (
                _iso(now_dt + timedelta(seconds=float(window))) if window > 0 else None
            )
            self._issue_decision_claim(
                case=case,
                service=service,
                outcome=outcome,
                decision_key=decision_key,
                statement_kind=reg.KIND_PERIOD_REPORT,
                period_index=p,
                observation_start=_iso(p_start),
                observation_end=_iso(p_end),
                report_key="reports_issued",
                report=report,
                now_dt=now_dt,
                now_iso=now_iso,
                challengeable_until=challengeable_until,
            )
            case = _load_case(case_id) or case

    def _tick_exception(
        self, case: dict[str, Any], service: dict[str, Any], now_dt: datetime, now_iso: str, report: dict[str, Any]
    ) -> None:
        """Review only after a registered trigger; idle has zero adapter calls.

        Trigger sources: a material whose ``content.trigger`` is true or whose
        ``content.signals`` is non-empty, or an explicit ``request_investigation``
        from a case party.  Materials alone do not invoke the adapter; the
        scheduler does, so interruption/retry semantics are uniform.
        """
        case_id = case["case_id"]
        if not case.get("triggered_at"):
            return
        if self._root_claim_for_case(case_id) is not None:
            return
        obs_start = _parse_dt(case["observation_start"])
        obs_end = _parse_dt(case["observation_end"])
        if now_dt <= obs_start:
            return
        if str(case.get("status")) in reg._CASE_TERMINAL_STATES:
            return
        if str(case.get("status")) == reg.CASE_AWAITING_MATERIAL:
            wait = case.get("material_wait_until")
            if wait and now_dt < _parse_dt(wait):
                return
            self._set_case_status(case_id, reg.CASE_UNDER_REVIEW, "material wait elapsed", now_dt)
            case = _load_case(case_id) or case
        if str(service.get("status")) in {reg.SERVICE_TERMINATED, reg.SERVICE_SUSPENDED}:
            self._issue_incomplete(
                case=case, service=service, decision_key=f"exception:{case_id}:incomplete",
                reason=f"service status {service.get('status')} before the exception review",
                report_key="incomplete_records", report=report, now_dt=now_dt, now_iso=now_iso,
            )
            return
        material_round = int(case.get("material_requests") or 0)
        decision_key = f"exception:{case_id}:r{material_round}"
        materials = self._service_materials(case, service, now_dt)
        # An exception opinion covers the observation window actually reviewed
        # up to the decision time (never future facts beyond ``now``).
        window_end = min(obs_end, now_dt)
        if window_end <= obs_start:
            window_end = min(obs_end, obs_start + timedelta(seconds=1))
        outcome = self._decide(
            decision_key=decision_key,
            case=case,
            decision_type="EXCEPTION",
            period_index=None,
            material_round=material_round,
            adapter_id=str(case.get("adapter_id") or service.get("adapter_id") or adapters.ADAPTER_OFFLINE_DETERMINISTIC),
            materials=materials,
            challenge=None,
            now_dt=now_dt,
            observation_start=_iso(obs_start),
            observation_end=_iso(window_end),
        )
        close_at_raw = case.get("close_at")
        close_at = _parse_dt(close_at_raw) if close_at_raw else None
        if outcome["status"] != "READY":
            if close_at is not None and now_dt > close_at:
                self._issue_incomplete(
                    case=case, service=service, decision_key=f"exception:{case_id}:incomplete",
                    reason=f"adapter failure before close: {outcome.get('error') or 'unknown'}",
                    report_key="incomplete_records", report=report, now_dt=now_dt, now_iso=now_iso,
                )
            return
        result = outcome["result"]
        policy = case.get("policy") or {}
        limit = int(policy.get("material_request_limit") or 0)
        if result.get("request_more") and material_round < limit:
            self._begin_material_request(
                case, service,
                message=f"exception review: {result.get('reason') or 'supplement requested'}",
                now_dt=now_dt, now_iso=now_iso, report=report,
            )
            return
        window = int(case.get("challenge_window_seconds") or 0)
        challengeable_until = _iso(now_dt + timedelta(seconds=float(window))) if window > 0 else None
        self._issue_decision_claim(
            case=case,
            service=service,
            outcome=outcome,
            decision_key=decision_key,
            statement_kind=reg.KIND_OPINION,
            period_index=None,
            observation_start=_iso(obs_start),
            observation_end=_iso(window_end),
            report_key="exception_reports",
            report=report,
            now_dt=now_dt,
            now_iso=now_iso,
            challengeable_until=challengeable_until,
        )

    def _tick_no_objection(
        self, case: dict[str, Any], service: dict[str, Any], now_dt: datetime, now_iso: str, report: dict[str, Any]
    ) -> None:
        """At the deadline: review valid challenges, or ``DEFAULT_PASS`` with no work.

        No adapter is invoked while the window is open or when no challenge
        exists.  ``DEFAULT_PASS`` is signed as a procedural no-objection pass
        with ``investigated=False``; it never claims an investigation happened.
        """
        case_id = case["case_id"]
        deadline_raw = case.get("challenge_deadline")
        deadline = _parse_dt(deadline_raw) if deadline_raw else _parse_dt(case["observation_end"])
        if now_dt < deadline:
            return
        if self._root_claim_for_case(case_id) is not None:
            return
        challenges = self._challenge_rows_for_case(case_id)
        if any(str(c.get("status")) in _CHALLENGE_LIVE_STATES for c in challenges):
            return  # review still pending; _tick_challenges retries
        if str(service.get("status")) not in {reg.SERVICE_ACTIVE, reg.SERVICE_EXITING}:
            self._issue_incomplete(
                case=case, service=service, decision_key=f"pass:{case_id}:incomplete",
                reason=f"service status {service.get('status')} at the no-objection deadline",
                report_key="incomplete_records", report=report, now_dt=now_dt, now_iso=now_iso,
            )
            return
        if any(str(c.get("status")) == reg.CHALLENGE_NO_REVIEW for c in challenges):
            self._issue_incomplete(
                case=case, service=service, decision_key=f"pass:{case_id}:noreview",
                reason="a challenge was filed but no independent review was available",
                report_key="incomplete_records", report=report, now_dt=now_dt, now_iso=now_iso,
            )
            return
        basis = {
            "basis": "no_valid_challenge_by_deadline",
            "investigated": False,
            "challenge_deadline": _iso(deadline),
            "challenge_window_seconds": int(case.get("challenge_window_seconds") or 0),
            "caveat": "procedural no-objection pass; no investigation was conducted and none is claimed",
        }
        with _atomic_write():
            claim, idempotent = self._create_claim(
                case,
                decision_key=f"pass:{case_id}",
                statement_kind=reg.KIND_NO_OBJECTION_PASS,
                conclusion=reg.CONCLUSION_DEFAULT_PASS,
                issued_at_iso=now_iso,
                issued_dt=now_dt,
                investigated=False,
                period_index=None,
                observation_start=case["observation_start"],
                observation_end=case["observation_end"],
                basis=basis,
                evidence_refs=[],
                signer_id=f"{case['service_id']}:officer",
                challengeable_until=None,
            )
        if not idempotent:
            report["no_objection_passes"].append(
                {"case_id": case_id, "claim_id": claim["claim_id"], "conclusion": claim["conclusion"], "investigated": False}
            )
