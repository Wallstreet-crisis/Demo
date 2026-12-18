"""Persistent attestation computation-failure markers (P0.3).

Synthetic failure rows live in ``attestation_decisions`` under a reserved
``failure:`` key prefix.  They never collide with adapter decisions
(``report:``/``exception:``/``review:``) and are only read by the dependency
check / scheduler audit; ``list_adapter_calls`` and credit views never
enumerate decisions.  A FAILED/PENDING row means "this cycle's result is
unknown; retry"; RESOLVED rows are kept only as audit history.

This module is a small mixin for :class:`AttestationService` (composed into
``_SchedulingMixin``) so the scheduling module stays within the P7 line
budget.  Marker writes/clars are idempotent and best-effort: a marker write
failure never masks the original tick exception or report.
"""

from __future__ import annotations

from typing import Any, Mapping
from uuid import uuid4

from ifrontier.core.logger import get_logger
from ifrontier.infra.sqlite import attestations as store
from ifrontier.services.attestation_registry import (
    _CHALLENGE_LIVE_STATES,
    _atomic_write,
    _iso,
    _load_challenge,
    _now,
)

_log = get_logger(__name__)

_FAILURE_KEY_PREFIX = "failure:"
_CYCLE_FAILURE_KEY = "failure:cycle"
_ACTIVE_FAILURE_STATUSES = ("FAILED", "PENDING")
_RESOLVED_FAILURE_STATUS = "RESOLVED"
_FAILURE_MAX_ERROR_CHARS = 200
# Index-friendly range for "decision_key LIKE 'failure:%'" on the UNIQUE
# decision_key index: ':' (0x3a) .. ';' (0x3b) covers exactly the prefix.
_FAILURE_KEY_RANGE_WHERE = (
    "decision_key >= 'failure:' AND decision_key < 'failure;' "
    "AND status IN ('FAILED', 'PENDING')"
)


def _failure_error_summary(error: object) -> str:
    """Public-safe error class/summary (never adapter input or material text)."""

    text = str(error or "").strip()
    if not text:
        return ""
    head = text.split(":", 1)[0].strip()
    return head[:_FAILURE_MAX_ERROR_CHARS]


class _FailureMarkerMixin:
    """Persistent per-tick failure markers stored in ``attestation_decisions``."""

    def _load_active_synthetic_failures(self) -> dict[str, dict[str, Any]]:
        """One indexed prefetch of active synthetic markers for a whole tick.

        A clean room has no rows, so all per-case marker bookkeeping is skipped
        (zero failure-related SQL per idle case).  When rows exist they are
        passed to :meth:`_persist_case_failures`, which only touches the cases
        that actually have a failure or a marker to clear.  The prefetch is a
        fresh read at tick start, so a changed failure state between ticks is
        never served from a stale cache.
        """

        rows = store.list_rows(
            store.TABLE_DECISIONS,
            where=_FAILURE_KEY_RANGE_WHERE,
            order_by="updated_at ASC, rowid ASC",
        )
        return {str(row.get("decision_key") or ""): row for row in rows}

    def record_cycle_failure(self, error: object, *, now_iso: str | None = None) -> None:
        """Best-effort persistent marker for a whole-tick failure.

        Called by the contract scheduler when its ``tick`` call raised, so a
        manual ``run_rules`` shortly after sees the same degraded state and
        defers attestation-dependent rules instead of paying on stale state.
        Never raises: the caller's original exception/report is authoritative.
        """

        try:
            stamp = str(now_iso) if now_iso is not None else _iso(_now())
            self._upsert_synthetic_failure(
                decision_key=_CYCLE_FAILURE_KEY,
                case_id="*",
                decision_type="CYCLE",
                error=str(error or "attestation tick failed")[:_FAILURE_MAX_ERROR_CHARS],
                now_iso=stamp,
                stage="cycle",
            )
        except Exception as exc:  # noqa: BLE001 - marker is best effort
            _log.warning("could not record attestation cycle failure: %s", exc)

    def _best_effort_record_cycle_failure(self, exc: BaseException, *, now_iso: str | None) -> None:
        self.record_cycle_failure(
            f"{type(exc).__name__}: {exc}"[:_FAILURE_MAX_ERROR_CHARS], now_iso=now_iso
        )

    def _best_effort_clear_cycle_failure(self, *, now_iso: str | None) -> None:
        try:
            stamp = str(now_iso) if now_iso is not None else _iso(_now())
            self._resolve_synthetic_failure(_CYCLE_FAILURE_KEY, stamp)
        except Exception as exc:  # noqa: BLE001 - marker cleanup is best effort
            _log.warning("could not clear attestation cycle failure: %s", exc)

    def _upsert_synthetic_failure(
        self,
        *,
        decision_key: str,
        case_id: str,
        decision_type: str,
        error: str,
        now_iso: str,
        period_index: int | None = None,
        challenge_id: str | None = None,
        stage: str | None = None,
    ) -> None:
        """Idempotently write one FAILED marker row in its own transaction."""

        key = str(decision_key)
        if not key.startswith(_FAILURE_KEY_PREFIX):
            raise ValueError("synthetic failure keys must start with 'failure:'")
        with _atomic_write():
            existing = store.get_row(store.TABLE_DECISIONS, "decision_key", key)
            if existing is None:
                store.insert_row(
                    store.TABLE_DECISIONS,
                    {
                        "decision_id": str(uuid4()),
                        "decision_key": key,
                        "case_id": str(case_id),
                        "period_index": period_index,
                        "decision_type": str(decision_type or "TICK").upper(),
                        "status": "FAILED",
                        "adapter_id": "system:tick",
                        "input_digest": "",
                        "input_json": {
                            "failure": {
                                "stage": str(stage or ""),
                                "challenge_id": str(challenge_id) if challenge_id else None,
                            }
                        },
                        "result_json": None,
                        "error": str(error or "")[:_FAILURE_MAX_ERROR_CHARS],
                        "attempts": 1,
                        "material_round": 0,
                        "created_at": now_iso,
                        "updated_at": now_iso,
                        "committed_claim_id": None,
                    },
                )
            else:
                store.update_row(
                    store.TABLE_DECISIONS,
                    "decision_key",
                    key,
                    {
                        "status": "FAILED",
                        "error": str(error or "")[:_FAILURE_MAX_ERROR_CHARS],
                        "attempts": int(existing.get("attempts") or 0) + 1,
                        "updated_at": now_iso,
                    },
                )

    def _resolve_synthetic_failure(self, decision_key: str, now_iso: str) -> None:
        """Mark one synthetic FAILED marker RESOLVED (idempotent)."""

        key = str(decision_key)
        if not key.startswith(_FAILURE_KEY_PREFIX):
            return
        with _atomic_write():
            row = store.get_row(store.TABLE_DECISIONS, "decision_key", key)
            if row is not None and str(row.get("status")) in _ACTIVE_FAILURE_STATUSES:
                store.update_row(
                    store.TABLE_DECISIONS,
                    "decision_key",
                    key,
                    {"status": _RESOLVED_FAILURE_STATUS, "updated_at": now_iso},
                )

    def _persist_case_failures(
        self,
        *,
        case: Mapping[str, Any],
        report: dict[str, Any],
        now_iso: str,
        error_start: int,
        pending_start: int,
        case_failed: bool,
        active_failures: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        """Persist this case's local failures and clear resolved markers.

        ``active_failures`` is the tick-start prefetch from
        :meth:`_load_active_synthetic_failures`.  In the common clean case
        (no new error/pending and no active synthetic marker for this case) the
        method returns before any SQL, so idle ticks stay within the P7 query
        budget.  Failure paths behave exactly as before.
        """

        try:
            case_id = str(case["case_id"])
            new_errors = [
                entry
                for entry in report["errors"][error_start:]
                if str(entry.get("case_id") or "") == case_id
            ]
            new_pending = [
                entry
                for entry in report["pending_failures"][pending_start:]
                if str(entry.get("case_id") or "") == case_id
            ]
            active = active_failures or {}
            case_prefix = f"{_FAILURE_KEY_PREFIX}{case_id}:"
            case_active = {
                key: row
                for key, row in active.items()
                if key.startswith(case_prefix)
            }
            if not new_errors and not new_pending and not case_active and not case_failed:
                return
            has_case_error = bool(case_failed)
            for entry in new_errors:
                stage = str(entry.get("stage") or "case")
                challenge_id = entry.get("challenge_id")
                if challenge_id and stage in {"review", "finalize"}:
                    key = f"{_FAILURE_KEY_PREFIX}{case_id}:challenge:{challenge_id}:{stage}"
                    self._upsert_synthetic_failure(
                        decision_key=key,
                        case_id=case_id,
                        decision_type="TICK",
                        error=str(entry.get("error") or ""),
                        now_iso=now_iso,
                        challenge_id=str(challenge_id),
                        stage=stage,
                    )
                else:
                    has_case_error = True
                    key = f"{_FAILURE_KEY_PREFIX}{case_id}:tick"
                    self._upsert_synthetic_failure(
                        decision_key=key,
                        case_id=case_id,
                        decision_type="TICK",
                        error=str(entry.get("error") or ""),
                        now_iso=now_iso,
                        stage=stage,
                    )
            # Adapter failures are already persisted by ``_decide``; only if a
            # report entry somehow had no decision row do we add a marker so a
            # pending failure can never be invisible to contract resolution.
            for entry in new_pending:
                if entry.get("decision_persisted"):
                    continue
                dkey = str(entry.get("decision_key") or "")
                if not dkey:
                    continue
                existing = store.get_row(store.TABLE_DECISIONS, "decision_key", dkey)
                if existing is None:
                    self._upsert_synthetic_failure(
                        decision_key=dkey if dkey.startswith(_FAILURE_KEY_PREFIX) else f"{_FAILURE_KEY_PREFIX}{case_id}:{dkey}",
                        case_id=case_id,
                        decision_type=str(entry.get("stage") or "REPORT").upper(),
                        error=str(entry.get("error") or ""),
                        now_iso=now_iso,
                        period_index=entry.get("period_index"),
                        challenge_id=entry.get("challenge_id"),
                        stage=str(entry.get("stage") or ""),
                    )
            tick_key = f"{_FAILURE_KEY_PREFIX}{case_id}:tick"
            if not has_case_error and tick_key in case_active:
                self._resolve_synthetic_failure(tick_key, now_iso)
            # Challenge-scoped markers clear only when the corresponding
            # operation is no longer pending (review done / finalize settled).
            for key in case_active:
                if ":challenge:" not in key:
                    continue
                tail = key[len(f"{_FAILURE_KEY_PREFIX}{case_id}:challenge:") :]
                challenge_id, _, stage = tail.rpartition(":")
                if not challenge_id or not stage:
                    continue
                challenge = _load_challenge(challenge_id)
                if challenge is None:
                    self._resolve_synthetic_failure(key, now_iso)
                    continue
                status = str(challenge.get("status") or "")
                detail = challenge.get("ruling_detail") or {}
                if stage == "review":
                    if status not in _CHALLENGE_LIVE_STATES:
                        self._resolve_synthetic_failure(key, now_iso)
                elif stage == "finalize":
                    if bool(challenge.get("final")) or bool(detail.get("finance_settled")):
                        self._resolve_synthetic_failure(key, now_iso)
        except Exception as exc:  # noqa: BLE001 - marker bookkeeping is best effort
            _log.warning("could not persist attestation case failure markers: %s", exc)

    @staticmethod
    def _append_pending_failure(
        report: dict[str, Any],
        *,
        case_id: str,
        stage: str,
        decision_key: str,
        error: object,
        period_index: int | None = None,
        challenge_id: str | None = None,
    ) -> None:
        report.setdefault("pending_failures", []).append(
            {
                "case_id": str(case_id),
                "stage": str(stage),
                "period_index": period_index,
                "challenge_id": challenge_id,
                "decision_key": str(decision_key or ""),
                "error": _failure_error_summary(error),
                "retryable": True,
                # ``_decide`` persists the FAILED/PENDING row before returning,
                # so no extra existence query is needed on the common path.
                "decision_persisted": True,
            }
        )
