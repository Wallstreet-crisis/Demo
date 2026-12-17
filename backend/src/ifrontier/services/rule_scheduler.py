from __future__ import annotations

import asyncio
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
            try:
                contract_ids = await asyncio.to_thread(self._fetch_active_contracts_with_rules, limit=self._batch_size)
            except Exception:
                contract_ids = []

            if attestation_result is not None and not attestation_result.get("ok"):
                # Do not execute contracts while the attestation cycle failed
                # before committing: a rule that reads a due statement or
                # review result must not pay (or default) on a half-observed
                # state.  The next cycle retries the idempotent attestation
                # tick before running any contract batch.
                self.last_tick_stats = {
                    "candidates": 0,
                    "completed": 0,
                    "failed": 0,
                    "duration_seconds": 0.0,
                    "skipped_contracts": True,
                    "attestation": attestation_result,
                }
            else:
                stats = await self._run_batch(contract_ids, sem)
                if attestation_result is not None:
                    stats["attestation"] = attestation_result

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
            self.last_attestation_stats = {
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
                "duration_seconds": time.monotonic() - started,
            }
            return dict(self.last_attestation_stats)
        if isinstance(report, dict):
            self.last_attestation_stats = {
                "ok": True,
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
                "errors": len(report.get("errors") or []),
            }
        else:
            self.last_attestation_stats = {
                "ok": True,
                "duration_seconds": time.monotonic() - started,
                "now": None,
            }
        return dict(self.last_attestation_stats)

    async def _run_batch(
        self, contract_ids: List[str], sem: asyncio.Semaphore
    ) -> dict[str, Any]:
        started = time.monotonic()
        completed = 0
        failed = 0
        for contract_id in contract_ids:
            if await self._run_one(contract_id, sem):
                completed += 1
            else:
                failed += 1
        if contract_ids:
            try:
                await asyncio.to_thread(mark_contracts_scheduled, contract_ids)
            except Exception as exc:
                _log.warning("failed to rotate contract scheduler cursor: %s", exc)
        self.last_tick_stats = {
            "candidates": len(contract_ids),
            "completed": completed,
            "failed": failed,
            "duration_seconds": time.monotonic() - started,
        }
        return self.last_tick_stats

    async def _run_one(self, contract_id: str, sem: asyncio.Semaphore) -> bool:
        async with sem:
            try:
                with trusted_system_execution():
                    await asyncio.to_thread(
                        self._contract_service.run_rules,
                        contract_id=contract_id,
                        actor_id="system:tick",
                    )
                return True
            except Exception as exc:
                _log.warning("run_rules failed: %s: %s", contract_id, exc)
                return False

    def _fetch_active_contracts_with_rules(self, *, limit: int) -> List[str]:
        contracts = list_contracts_with_rules(limit=int(limit))
        contract_ids: List[str] = []
        for contract in contracts:
            policy = contract.trigger_policy if isinstance(contract.trigger_policy, dict) else {}
            run_rules = policy.get("run_rules") if isinstance(policy, dict) else {}
            mode = str(run_rules.get("execution_mode") or "MANUAL_OR_SCHEDULED").upper() if isinstance(run_rules, dict) else "MANUAL_OR_SCHEDULED"
            if mode in {"SCHEDULED", "MANUAL_OR_SCHEDULED"}:
                contract_ids.append(contract.contract_id)
        return contract_ids
