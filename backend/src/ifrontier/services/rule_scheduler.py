from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Awaitable, Callable, List, Optional

from ifrontier.core.logger import get_logger
from ifrontier.infra.sqlite.contracts import (
    list_contracts_with_rules,
    mark_contracts_scheduled,
)
from ifrontier.services.contracts import ContractService, trusted_system_execution

_log = get_logger(__name__)


class ContractRuleScheduler:
    def __init__(
        self,
        *,
        contract_service: ContractService,
        attestation_service: Any | None = None,
        tick_interval_seconds: float = 1.0,
        batch_size: int = 50,
        max_concurrency: int = 5,
        channel_for_online_stats: Optional[str] = None,
        get_channel_size: Optional[Callable[[str], Awaitable[int]]] = None,
        bypass_human_gate: bool = False,
    ) -> None:
        self._contract_service = contract_service
        # When wired by a room engine, this scheduler is the single economic
        # cycle driver for the room: at each cycle it first commits due
        # attestation work (periodic reports, challenges/reviews, deferred
        # rulings and settlements) and only then selects and executes contract
        # rule batches.  Contracts therefore evaluate against the versions
        # committed in that same cycle, never against whichever of two
        # independent background tasks happened to wake first.
        self._attestation_service = attestation_service
        self._tick_interval_seconds = float(tick_interval_seconds)
        self._batch_size = int(batch_size)
        self._max_concurrency = int(max_concurrency)

        self._channel_for_online_stats = str(channel_for_online_stats) if channel_for_online_stats else None
        self._get_channel_size = get_channel_size

        self._stop = asyncio.Event()
        self._task: Optional[asyncio.Task[None]] = None
        self._bypass_human_gate = bool(bypass_human_gate)
        self.last_tick_stats: dict[str, Any] = {}
        self.last_attestation_stats: dict[str, Any] = {}
        # Per-fetch classification of whether each scheduled contract's terms
        # declare/reference attestation.  Filled by
        # ``_fetch_active_contracts_with_rules`` from the records it already
        # reads (no extra DB access); an entry absent here means "unknown" and
        # is treated conservatively as attestation-dependent on cycle failure.
        self._last_fetched_attestation_dependency: dict[str, bool] = {}

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        # A scheduler that was stopped may be started again (for example a
        # room reactivated without rebuilding its engine).  Each run owns a
        # fresh stop event; a running start() is idempotent.
        self._stop = asyncio.Event()
        self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        self._stop.set()
        if self._task is None:
            return
        try:
            await self._task
        finally:
            self._task = None

    async def _run_loop(self) -> None:
        # Contract rules can compete for the same cash/positions.  Process a
        # batch in the stable order returned by the SQL cursor so the same
        # inputs always produce the same payer; never let thread scheduling
        # decide who is paid first.  The legacy max_concurrency option is kept
        # for API compatibility, but obligation execution is serialized.
        sem = asyncio.Semaphore(1)

        while not self._stop.is_set():
            if not self._bypass_human_gate and self._get_channel_size and self._channel_for_online_stats:
                try:
                    online = int(await self._get_channel_size(self._channel_for_online_stats))
                except Exception:
                    online = 0
                if online <= 0:
                    try:
                        await asyncio.wait_for(self._stop.wait(), timeout=self._tick_interval_seconds)
                    except asyncio.TimeoutError:
                        pass
                    continue
            attestation_result = await self._run_attestation_cycle()
            self._last_fetched_attestation_dependency = {}
            try:
                contract_ids = await asyncio.to_thread(self._fetch_active_contracts_with_rules, limit=self._batch_size)
            except Exception:
                contract_ids = []

            # Only a whole-cycle tick failure (``cycle_failed``) blocks rules:
            # the impact scope is unknown, so contracts that declare/reference
            # attestation are skipped conservatively while unrelated contracts
            # keep running.  Local per-case errors / pending adapter retries
            # (``ok`` is also false then, but ``cycle_failed`` is false) do
            # NOT skip the batch: ``run_rules`` defers only the affected rules
            # precisely, so unrelated contracts and rules in the same batch
            # continue and failure-free rules execute normally.
            cycle_failed = bool(attestation_result is not None and attestation_result.get("cycle_failed"))
            runnable_ids = contract_ids
            skipped_ids: List[str] = []
            if cycle_failed:
                runnable_ids, skipped_ids = await asyncio.to_thread(
                    self._select_runnable_without_attestation, contract_ids
                )
            # Keep the historical two-argument ``_run_batch(ids, sem)`` call
            # shape (tests/tools may wrap it); rotate the skipped contracts in
            # a separate step so a broken attestation contract cannot starve
            # unrelated ones either.
            stats = await self._run_batch(runnable_ids, sem)
            if cycle_failed and skipped_ids:
                try:
                    await asyncio.to_thread(mark_contracts_scheduled, list(skipped_ids))
                except Exception as exc:
                    _log.warning("failed to rotate skipped contract scheduler cursor: %s", exc)
            if attestation_result is not None:
                stats["attestation"] = attestation_result
                if cycle_failed:
                    stats["skipped_contracts"] = True
                    stats["skipped_attestation_dependent"] = len(skipped_ids)
                    if skipped_ids:
                        stats["skipped_contract_ids"] = list(skipped_ids)

            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._tick_interval_seconds)
            except asyncio.TimeoutError:
                pass

    async def _run_attestation_cycle(self) -> dict[str, Any] | None:
        """Commit due attestation work before this cycle's contract batch.

        The call runs in a worker thread so one room's large batch of due
        periodic cases cannot block the event loop that serves other rooms.
        It uses the room economic clock (``now=None``); no wall clock or
        caller supplied instant is introduced here.  A failure is recorded and
        causes the contract batch for this cycle to be skipped; the next cycle
        retries the same idempotent tick.
        """
        if self._attestation_service is None:
            return None
        started = time.monotonic()
        try:
            report = await asyncio.to_thread(self._attestation_service.tick, now=None)
        except Exception as exc:  # noqa: BLE001 - one room must not kill its loop
            _log.warning("attestation tick failed before contract batch: %s: %s", type(exc).__name__, exc)
            # Persist a best-effort whole-cycle failure marker so a manual
            # run_rules right after (or a restarted scheduler) sees the same
            # degraded state and defers attestation-dependent rules instead of
            # evaluating stale certification state.  This must not mask the
            # original tick exception or replace the ok=False report below.
            try:
                recorder = getattr(self._attestation_service, "record_cycle_failure", None)
                if callable(recorder):
                    await asyncio.to_thread(recorder, f"{type(exc).__name__}: {exc}")
            except Exception as marker_exc:  # noqa: BLE001
                _log.warning("could not persist attestation cycle failure marker: %s", marker_exc)
            self.last_attestation_stats = {
                "ok": False,
                "cycle_failed": True,
                "error": f"{type(exc).__name__}: {exc}",
                "duration_seconds": time.monotonic() - started,
            }
            return dict(self.last_attestation_stats)
        if isinstance(report, dict):
            errors = list(report.get("errors") or [])
            pending = list(report.get("pending_failures") or [])
            clean = not errors and not pending
            self.last_attestation_stats = {
                # ``ok`` means the tick completed cleanly with no system
                # computation failure; local errors/pending retries set it to
                # False while ``cycle_failed`` stays False (batch continues).
                "ok": clean,
                "cycle_failed": False,
                "duration_seconds": time.monotonic() - started,
                "now": report.get("now"),
                "reports_issued": len(report.get("reports_issued") or []),
                "exception_reports": len(report.get("exception_reports") or []),
                "missing_reports": len(report.get("missing_reports") or []),
                "no_objection_passes": len(report.get("no_objection_passes") or []),
                "challenges_reviewed": len(report.get("challenges_reviewed") or []),
                "challenges_finalized": len(report.get("challenges_finalized") or []),
                "cases_closed": len(report.get("cases_closed") or []),
                "adapter_calls": report.get("adapter_calls", 0),
                "errors": len(errors),
                "pending_failures": len(pending),
                "failures": self._failure_summaries(errors, pending),
            }
        else:
            self.last_attestation_stats = {
                "ok": True,
                "cycle_failed": False,
                "duration_seconds": time.monotonic() - started,
                "now": None,
            }
        return dict(self.last_attestation_stats)

    async def _run_batch(
        self,
        contract_ids: List[str],
        sem: asyncio.Semaphore,
        *,
        rotate_ids: Optional[List[str]] = None,
    ) -> dict[str, Any]:
        started = time.monotonic()
        completed = 0
        failed = 0
        deferred_contracts = 0
        deferred_rules: List[dict[str, Any]] = []
        for contract_id in contract_ids:
            summary = await self._run_one(contract_id, sem)
            if summary is not None:
                completed += 1
                rules = list(summary.get("deferred_rules") or [])
                if rules:
                    deferred_contracts += 1
                    for item in rules:
                        deferred_rules.append({"contract_id": contract_id, **dict(item)})
            else:
                failed += 1
        cursor_ids = list(rotate_ids) if rotate_ids is not None else list(contract_ids)
        if cursor_ids:
            try:
                await asyncio.to_thread(mark_contracts_scheduled, cursor_ids)
            except Exception as exc:
                _log.warning("failed to rotate contract scheduler cursor: %s", exc)
        self.last_tick_stats = {
            "candidates": len(contract_ids),
            "completed": completed,
            "failed": failed,
            "deferred": deferred_contracts,
            "deferred_rules": deferred_rules,
            "duration_seconds": time.monotonic() - started,
        }
        return self.last_tick_stats

    async def _run_one(
        self, contract_id: str, sem: asyncio.Semaphore
    ) -> Optional[dict[str, Any]]:
        async with sem:
            try:
                with trusted_system_execution():
                    summary = await asyncio.to_thread(
                        self._contract_service.run_rules,
                        contract_id=contract_id,
                        actor_id="system:tick",
                    )
                if isinstance(summary, dict):
                    return summary
                return {
                    "contract_id": contract_id,
                    "deferred": False,
                    "deferred_rules": [],
                    "evaluated_rules": [],
                    "executed_rules": [],
                }
            except Exception as exc:
                _log.warning("run_rules failed: %s: %s", contract_id, exc)
                return None

    @staticmethod
    def _failure_summaries(
        errors: List[Any], pending: List[Any]
    ) -> List[dict[str, Any]]:
        """Audit-safe failure summary (case ids/periods/stages, never material)."""

        out: List[dict[str, Any]] = []
        for entry in errors:
            if not isinstance(entry, dict):
                continue
            raw_error = str(entry.get("error") or "")
            out.append(
                {
                    "kind": "exception",
                    "case_id": entry.get("case_id"),
                    "challenge_id": entry.get("challenge_id"),
                    "stage": entry.get("stage") or "case",
                    "error_type": raw_error.split(":", 1)[0].strip()[:80],
                }
            )
        for entry in pending:
            if not isinstance(entry, dict):
                continue
            out.append(
                {
                    "kind": "pending",
                    "case_id": entry.get("case_id"),
                    "challenge_id": entry.get("challenge_id"),
                    "period_index": entry.get("period_index"),
                    "stage": entry.get("stage"),
                    "error_type": str(entry.get("error") or "")[:80],
                }
            )
        return out

    def _select_runnable_without_attestation(
        self, contract_ids: List[str]
    ) -> tuple[List[str], List[str]]:
        """Split a batch into attestation-independent vs dependent contracts.

        Used only after a whole-cycle certification failure, when the impact
        scope is unknown.  Contracts that cannot be inspected (missing/malformed
        terms) are treated as dependent and skipped conservatively; any contract
        that declares ``attestation_bindings`` or contains an ``attestation:``
        reference is skipped.  All contracts without such a dependency keep
        running.
        """

        runnable: List[str] = []
        skipped: List[str] = []
        for contract_id in contract_ids:
            depends = self._last_fetched_attestation_dependency.get(str(contract_id))
            if depends is None or depends:
                skipped.append(contract_id)
            else:
                runnable.append(contract_id)
        return runnable, skipped

    @staticmethod
    def _terms_depend_on_attestation(raw: Any) -> bool:
        """Whether contract terms declare or reference attestation (conservative)."""

        try:
            terms = json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError):
            return True
        if not isinstance(terms, dict):
            return True
        if "attestation_bindings" in terms and terms.get("attestation_bindings") is not None:
            return True
        try:
            return "attestation:" in json.dumps(terms, ensure_ascii=False)
        except (TypeError, ValueError):
            return True

    def _fetch_active_contracts_with_rules(self, *, limit: int) -> List[str]:
        contracts = list_contracts_with_rules(limit=int(limit))
        contract_ids: List[str] = []
        dependency: dict[str, bool] = {}
        for contract in contracts:
            policy = contract.trigger_policy if isinstance(contract.trigger_policy, dict) else {}
            run_rules = policy.get("run_rules") if isinstance(policy, dict) else {}
            mode = str(run_rules.get("execution_mode") or "MANUAL_OR_SCHEDULED").upper() if isinstance(run_rules, dict) else "MANUAL_OR_SCHEDULED"
            if mode in {"SCHEDULED", "MANUAL_OR_SCHEDULED"}:
                contract_ids.append(contract.contract_id)
                dependency[str(contract.contract_id)] = self._terms_depend_on_attestation(
                    getattr(contract, "terms_json", None)
                )
        self._last_fetched_attestation_dependency = dependency
        return contract_ids
