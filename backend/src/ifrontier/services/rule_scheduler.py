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
        tick_interval_seconds: float = 1.0,
        batch_size: int = 50,
        max_concurrency: int = 5,
        channel_for_online_stats: Optional[str] = None,
        get_channel_size: Optional[Callable[[str], Awaitable[int]]] = None,
        bypass_human_gate: bool = False,
    ) -> None:
        self._contract_service = contract_service
        self._tick_interval_seconds = float(tick_interval_seconds)
        self._batch_size = int(batch_size)
        self._max_concurrency = int(max_concurrency)

        self._channel_for_online_stats = str(channel_for_online_stats) if channel_for_online_stats else None
        self._get_channel_size = get_channel_size

        self._stop = asyncio.Event()
        self._task: Optional[asyncio.Task[None]] = None
        self._bypass_human_gate = bool(bypass_human_gate)
        self.last_tick_stats: dict[str, Any] = {}

    def start(self) -> None:
        if self._task is not None:
            return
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
            try:
                contract_ids = await asyncio.to_thread(self._fetch_active_contracts_with_rules, limit=self._batch_size)
            except Exception:
                contract_ids = []

            await self._run_batch(contract_ids, sem)

            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._tick_interval_seconds)
            except asyncio.TimeoutError:
                pass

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
