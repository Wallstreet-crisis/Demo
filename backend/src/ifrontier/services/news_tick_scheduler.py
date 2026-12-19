from __future__ import annotations

import asyncio
import inspect
import os
from typing import Any, Awaitable, Callable, Dict, Optional

from ifrontier.core.logger import get_logger
from ifrontier.services.news_tick import NewsTickEngine

_log = get_logger(__name__)


class NewsTickScheduler:
    def __init__(
        self,
        *,
        tick_engine: NewsTickEngine,
        tick_interval_seconds: float = 1.0,
        batch_size: int = 50,
        broadcaster: Callable[[Dict[str, Any]], Awaitable[None]],
        channel_for_online_stats: Optional[str] = None,
        get_channel_size: Optional[Callable[[str], Awaitable[int]]] = None,
        bypass_human_gate: bool = False,
    ) -> None:
        self._tick_engine = tick_engine
        self._tick_interval_seconds = float(tick_interval_seconds)
        self._batch_size = int(batch_size)
        self._broadcaster = broadcaster

        self._channel_for_online_stats = str(channel_for_online_stats) if channel_for_online_stats else None
        self._get_channel_size = get_channel_size

        self._stop = asyncio.Event()
        self._task: Optional[asyncio.Task[None]] = None
        self._bypass_human_gate = bool(bypass_human_gate)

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
        verbose = str(os.getenv("IF_SCHEDULER_VERBOSE") or "").strip().lower() in {"1", "true", "yes", "on"}
        if verbose:
            _log.info("Starting loop (interval=%ss)", self._tick_interval_seconds)
        while not self._stop.is_set():
            if not self._bypass_human_gate and self._get_channel_size and self._channel_for_online_stats:
                try:
                    online = int(await self._get_channel_size(self._channel_for_online_stats))
                except Exception:
                    online = 0
                if online <= 0:
                    # Round 25: due bot reactions, propagation hops and
                    # promotion batches must not freeze merely because every
                    # human websocket disconnected.  Process only due time
                    # work (never random spawns/scenario generation) while
                    # the room is empty; resume full ticks once someone is
                    # online.  Engines without the hook keep the old gate.
                    due_result = await self._process_due_only()
                    if due_result is not None:
                        await self._broadcast_tick_result(due_result)
                    try:
                        await asyncio.wait_for(self._stop.wait(), timeout=self._tick_interval_seconds)
                    except asyncio.TimeoutError:
                        pass
                    continue
            try:
                result = await self._tick_engine.tick(
                    now=None,
                    limit=self._batch_size,
                )
                if (result or {}).get("chains"):
                    if verbose:
                        _log.info("Ticked %d active chains", len(result['chains']))
            except Exception as e:
                if verbose:
                    _log.warning("Tick error: %s", e)
                result = {"chains": []}

            await self._broadcast_tick_result(result)

            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._tick_interval_seconds)
            except asyncio.TimeoutError:
                pass

    async def _process_due_only(self) -> Optional[Dict[str, Any]]:
        """Process due time work for an empty room, if the engine supports it.

        Returns the engine result when there was due work, otherwise ``None``
        (the caller then keeps the historical presence gate).  An engine
        without the hook keeps the old behaviour.
        """
        probe = getattr(self._tick_engine, "pending_due_count", None)
        due_only = getattr(self._tick_engine, "process_due_only", None)
        if not callable(probe) or not callable(due_only):
            return None
        try:
            pending = int(probe(now=None) or 0)
        except Exception:
            pending = 0
        if pending <= 0:
            return None
        try:
            result = due_only(now=None)
            if inspect.isawaitable(result):
                result = await result
            return result if isinstance(result, dict) else {}
        except Exception as exc:
            _log.warning("Due-only tick failed: %s", exc)
            return {}

    async def _broadcast_tick_result(self, result: Optional[Dict[str, Any]]) -> None:
        """Broadcast events produced by a full or due-only tick."""
        # 广播 tick 产生的系统生成事件 (Spawned events)
        for ev in (result or {}).get("spawned_events", []) or []:
            if ev and isinstance(ev, dict):
                await self._broadcaster(ev)

        # 广播 tick 产生的事件 (Chains)
        for chain in (result or {}).get("chains", []) or []:
            for action in (chain or {}).get("actions", []) or []:
                # 1) 普通事件 (News events)
                for ev in (action or {}).get("events", []) or []:
                    if ev and isinstance(ev, dict):
                        await self._broadcaster(ev)

                # 2) 紧急 Bot 反应事件 (Emergency bot reactions)
                for ev in (action or {}).get("emergency_events", []) or []:
                    if ev and isinstance(ev, dict):
                        await self._broadcaster(ev)

        # 3) Due-only tick: events emitted by due handlers / direct events.
        for ev in (result or {}).get("events", []) or []:
            if ev is None:
                continue
            if isinstance(ev, dict):
                await self._broadcaster(ev)
            else:
                dump = getattr(ev, "model_dump", None)
                if callable(dump):
                    await self._broadcaster(dump())
