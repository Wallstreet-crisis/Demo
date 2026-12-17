"""Retry-safe adapter boundary for attestation decisions (persisted READY/COMMITTED reuse)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping, Sequence
from uuid import uuid4
import time

from ifrontier.services.attestation_registry import (
    AttestationValidationError,
    _atomic_write,
    _iso,
    _load_decision,
)
from ifrontier.infra.sqlite import attestations as store
from ifrontier.services import attestation_adapters as adapters
from ifrontier.services import attestation_registry as reg


SUPPORTED_DECISION_TYPES = {"REPORT", "EXCEPTION", "REVIEW"}


class _AdapterDecisionMixin:
    """Adapter observability and the persisted decision protocol."""

    def adapter_call_count(
        self, *, case_id: str | None = None, decision_key: str | None = None
    ) -> int:
        """Number of actual adapter invocations persisted in this room.

        Includes failed attempts (they are recorded as ``ERROR``) and excludes
        cached decisions / idle ticks / read paths.  This is the DB-backed
        counter; an adapter's in-memory counter resets on restart.
        """
        store.ensure_schema(readonly=True)
        clauses: list[str] = []
        params: list[Any] = []
        if case_id is not None:
            clauses.append("case_id = ?")
            params.append(case_id)
        if decision_key is not None:
            clauses.append("decision_key = ?")
            params.append(decision_key)
        where = " AND ".join(clauses)
        return store.count_rows(store.TABLE_ADAPTER_CALLS, where=where, params=params)

    def list_adapter_calls(
        self, *, case_id: str | None = None, decision_key: str | None = None
    ) -> list[dict[str, Any]]:
        store.ensure_schema(readonly=True)
        clauses: list[str] = []
        params: list[Any] = []
        if case_id is not None:
            clauses.append("case_id = ?")
            params.append(case_id)
        if decision_key is not None:
            clauses.append("decision_key = ?")
            params.append(decision_key)
        rows = store.list_rows(
            store.TABLE_ADAPTER_CALLS,
            where=" AND ".join(clauses),
            params=params,
            # ``call_id`` is a random UUID: within one economic timestamp the
            # insertion order (rowid) is the only stable chronological tie-break.
            order_by="called_at ASC, rowid ASC",
        )
        out = []
        for row in rows:
            item = dict(row)
            item["result_digest"] = item.get("result_digest")
            out.append(item)
        return out

    def _adapter_case(self, case: Mapping[str, Any], *, review: bool = False, reviewer: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Build the case view handed to the adapter; only abstract fields."""
        adapter_case = dict(case)
        policy = dict(case.get("adapter_policy") or {})
        if review:
            review_policy = (case.get("policy") or {}).get("review") or {}
            policy = reg._deep_merge(policy, review_policy.get("adapter_policy") or {})
            if reviewer is not None:
                policy = reg._deep_merge(policy, (reviewer.get("terms") or {}).get("adapter_policy") or {})
        adapter_case["adapter_policy"] = policy
        return adapter_case

    def _decide(
        self,
        *,
        decision_key: str,
        case: Mapping[str, Any],
        decision_type: str,
        period_index: int | None,
        material_round: int,
        adapter_id: str,
        materials: Sequence[Mapping[str, Any]],
        challenge: Mapping[str, Any] | None,
        now_dt: datetime,
        reviewer: Mapping[str, Any] | None = None,
        observation_start: str | None = None,
        observation_end: str | None = None,
    ) -> dict[str, Any]:
        """Run (or reuse) one persisted adapter decision.

        Persistence protocol:
        1. a ``PENDING`` decision row pins the key/input;
        2. the adapter is called outside a DB transaction (no locks held while
           an external model/adapter would run);
        3. the call is recorded and the sanitised result persisted as ``READY``
           (or ``FAILED`` with no result);
        4. the caller commits the statement separately and marks the decision
           ``COMMITTED``.  A retry after a crash between 3 and 4 reuses the
           ``READY`` result and never calls the adapter again.

        A failed attempt carries no conclusion; retrying it is allowed.
        """
        store.ensure_schema()
        now_iso = _iso(now_dt)
        dtype = str(decision_type or "").upper()
        if dtype not in SUPPORTED_DECISION_TYPES:
            raise AttestationValidationError(f"unsupported decision type: {decision_type!r}")
        adapter_case = self._adapter_case(case, review=(dtype == "REVIEW"), reviewer=reviewer)
        # The adapter must review the *specific* stated window (a half-open
        # period for PERIODIC, or the effective review window for EXCEPTION /
        # REVIEW), never the whole case window: a report for period p cannot
        # silently cover later periods (design 18 E01 §6).
        if observation_start is not None:
            adapter_case["observation_start"] = observation_start
        if observation_end is not None:
            adapter_case["observation_end"] = observation_end
        adapter_case["material_requests"] = int(case.get("material_requests") or 0)
        adapter_input = adapters.build_adapter_input(
            case=adapter_case,
            decision_type=dtype,
            materials=list(materials),
            period_index=period_index,
            challenge=challenge,
        )
        input_digest = adapters.digest_payload(adapter_input)
        material_ids = [m["material_id"] for m in adapter_input.get("materials", []) if m.get("material_id")]

        with _atomic_write():
            existing = _load_decision(decision_key)
            if existing is not None and str(existing.get("status")) in {"READY", "COMMITTED"} and existing.get("result") is not None:
                stored_input = existing.get("input") or {}
                stored_ids = [
                    str(m.get("material_id"))
                    for m in (stored_input.get("materials") or [])
                    if isinstance(m, Mapping) and m.get("material_id")
                ]
                stored_count = existing["result"].get("_materials_considered")
                return {
                    "decision_key": decision_key,
                    "decision_id": existing["decision_id"],
                    "status": "READY",
                    "result": existing["result"],
                    "cached": True,
                    "error": None,
                    "adapter_call_id": None,
                    "material_ids": stored_ids,
                    "materials_considered": int(stored_count) if stored_count is not None else len(stored_ids),
                }
            if existing is None:
                decision_id = str(uuid4())
                store.insert_row(
                    store.TABLE_DECISIONS,
                    {
                        "decision_id": decision_id,
                        "decision_key": decision_key,
                        "case_id": case["case_id"],
                        "period_index": period_index,
                        "decision_type": dtype,
                        "status": "PENDING",
                        "adapter_id": str(adapter_id),
                        "input_digest": input_digest,
                        "input_json": adapter_input,
                        "result_json": None,
                        "error": None,
                        "attempts": 0,
                        "material_round": int(material_round),
                        "created_at": now_iso,
                        "updated_at": now_iso,
                        "committed_claim_id": None,
                    },
                )
            else:
                decision_id = existing["decision_id"]
                store.update_row(
                    store.TABLE_DECISIONS,
                    "decision_key",
                    decision_key,
                    {
                        "status": "PENDING",
                        "adapter_id": str(adapter_id),
                        "input_digest": input_digest,
                        "input_json": adapter_input,
                        "error": None,
                        "material_round": int(material_round),
                        "updated_at": now_iso,
                    },
                )
            previous_attempts = int(existing.get("attempts") or 0) if existing else 0

        try:
            adapter = self.adapters.get(adapter_id)
        except Exception as exc:  # unregistered adapter: no call happened
            error = f"adapter unavailable: {exc}"
            with _atomic_write():
                current = _load_decision(decision_key) or {}
                store.update_row(
                    store.TABLE_DECISIONS,
                    "decision_key",
                    decision_key,
                    {"status": "FAILED", "error": error, "updated_at": now_iso,
                     "attempts": int(current.get("attempts") or previous_attempts)},
                )
            return {
                "decision_key": decision_key,
                "decision_id": decision_id,
                "status": "FAILED",
                "result": None,
                "cached": False,
                "error": error,
                "adapter_call_id": None,
                "material_ids": material_ids,
                "materials_considered": len(material_ids),
            }

        started = time.monotonic()
        try:
            raw_result = adapter.decide(adapter_input)
            result = adapters.sanitize_adapter_result(raw_result)
            error = None
        except Exception as exc:  # noqa: BLE001 - adapter boundary must be fail-safe
            result = None
            error = f"{type(exc).__name__}: {exc}"
        duration_ms = round((time.monotonic() - started) * 1000.0, 3)

        call_id = str(uuid4())
        outcome = "OK" if result is not None else "ERROR"
        result_digest = adapters.digest_payload(result) if result is not None else None
        result_with_count = dict(result) if result is not None else None
        if result_with_count is not None:
            # Informational only; sanitise strips unknown keys before any claim.
            result_with_count["_materials_considered"] = len(material_ids)
        with _atomic_write():
            store.insert_row(
                store.TABLE_ADAPTER_CALLS,
                {
                    "call_id": call_id,
                    "decision_key": decision_key,
                    "adapter_id": str(adapter_id),
                    "case_id": case["case_id"],
                    "period_index": period_index,
                    "decision_type": dtype,
                    "input_digest": input_digest,
                    "outcome": outcome,
                    "error": error,
                    "called_at": now_iso,
                    "duration_ms": duration_ms,
                    "result_digest": result_digest,
                },
            )
            current = _load_decision(decision_key) or {}
            store.update_row(
                store.TABLE_DECISIONS,
                "decision_key",
                decision_key,
                {
                    "status": "READY" if result is not None else "FAILED",
                    "result_json": result_with_count,
                    "error": error,
                    "attempts": int(current.get("attempts") or previous_attempts) + 1,
                    "input_digest": input_digest,
                    "input_json": adapter_input,
                    "adapter_id": str(adapter_id),
                    "material_round": int(material_round),
                    "updated_at": now_iso,
                },
            )
        return {
            "decision_key": decision_key,
            "decision_id": decision_id,
            "status": "READY" if result is not None else "FAILED",
            "result": result,
            "cached": False,
            "error": error,
            "adapter_call_id": call_id,
            "material_ids": material_ids,
            "materials_considered": len(material_ids),
        }

    def _mark_decision_committed(self, decision_key: str, claim_id: str, now_iso: str) -> None:
        store.update_row(
            store.TABLE_DECISIONS,
            "decision_key",
            decision_key,
            {"status": "COMMITTED", "committed_claim_id": claim_id, "updated_at": now_iso},
        )
