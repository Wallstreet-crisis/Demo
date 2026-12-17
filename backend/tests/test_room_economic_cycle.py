"""Room economic-cycle ordering: attestation commits before contract rules.

Design 23 §2 requires one room-level attestation tick owner and a deterministic
same-cycle order: due statements/reviews/deferred settlements are committed
before contracts that read them are evaluated.  The production scheduler
(``ContractRuleScheduler`` with an ``attestation_service``) is that owner.
These tests use a tiny fake attestation/contract pair to pin the ordering,
failure/retry, idempotent start and stop semantics without depending on the
authentication fixtures.
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.services import rule_scheduler as rs_module  # noqa: E402
from ifrontier.services.rule_scheduler import ContractRuleScheduler  # noqa: E402


class _FakeAttestation:
    def __init__(self, *, fail_times: int = 0, delay: float = 0.0) -> None:
        self.calls: list[float] = []
        self.fail_times = int(fail_times)
        self.delay = float(delay)
        self._lock = __import__("threading").Lock()

    def tick(self, *, now=None) -> dict[str, Any]:
        if self.delay:
            time.sleep(self.delay)
        with self._lock:
            self.calls.append(time.monotonic())
            call_no = len(self.calls)
        if call_no <= self.fail_times:
            raise RuntimeError("simulated attestation tick failure")
        return {
            "now": now,
            "reports_issued": [],
            "no_objection_passes": [],
            "challenges_reviewed": [],
            "challenges_finalized": [],
            "cases_closed": [],
            "adapter_calls": 0,
            "errors": [],
        }


class _FakeContractService:
    def __init__(self, order: list[str], *, fail_times: int = 0) -> None:
        self.order = order
        self.fail_times = int(fail_times)
        self.calls: list[tuple[str, str]] = []

    def run_rules(self, *, contract_id: str, actor_id: str) -> None:
        self.calls.append((contract_id, actor_id))
        if len(self.calls) <= self.fail_times:
            raise RuntimeError("simulated rule failure")
        self.order.append("contract")


async def _wait_until(predicate, *, timeout: float = 3.0, interval: float = 0.01) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError("condition was not reached before timeout")


def _make_scheduler(
    monkeypatch,
    *,
    attestation,
    order: list[str],
    contract_ids: list[str] | None = None,
    contract_service: _FakeContractService | None = None,
    interval: float = 0.01,
) -> ContractRuleScheduler:
    monkeypatch.setattr(rs_module, "mark_contracts_scheduled", lambda ids: None)
    service = contract_service or _FakeContractService(order)
    scheduler = ContractRuleScheduler(
        contract_service=service,  # type: ignore[arg-type]
        attestation_service=attestation,
        tick_interval_seconds=interval,
        batch_size=5,
        bypass_human_gate=True,
    )
    # Use a deterministic fake candidate list without requiring DB tables.
    scheduler._fetch_active_contracts_with_rules = lambda *, limit: list(  # type: ignore[method-assign]
        contract_ids or ["contract:1"]
    )
    return scheduler


def test_attestation_cycle_commits_before_contract_batch(monkeypatch) -> None:
    order: list[str] = []

    class _Att(_FakeAttestation):
        def tick(self, *, now=None):
            order.append("attestation")
            return super().tick(now=now)

    async def scenario() -> None:
        att = _Att()
        contract = _FakeContractService(order)
        scheduler = _make_scheduler(monkeypatch, attestation=att, order=order, contract_service=contract)
        scheduler.start()
        scheduler.start()  # idempotent while running
        await _wait_until(lambda: len(contract.calls) >= 2)
        await scheduler.stop()
        assert order[:4] == ["attestation", "contract", "attestation", "contract"]
        assert contract.calls[0] == ("contract:1", "system:tick")
        stats = scheduler.last_tick_stats
        assert stats["candidates"] == 1 and stats["completed"] == 1
        assert stats["attestation"]["ok"] is True
        assert stats["attestation"]["adapter_calls"] == 0

        calls_after_stop = len(att.calls)
        await asyncio.sleep(0.05)
        assert len(att.calls) == calls_after_stop  # stopped: no more callbacks
        assert scheduler._task is None

        # A stopped scheduler can be started again; it gets a fresh stop event.
        scheduler.start()
        await _wait_until(lambda: len(contract.calls) >= 3)
        await scheduler.stop()
        assert order[-2:] == ["attestation", "contract"]

    asyncio.run(scenario())


def test_attestation_failure_skips_contract_batch_and_retries_next_cycle(monkeypatch) -> None:
    order: list[str] = []

    async def scenario() -> None:
        att = _FakeAttestation(fail_times=1)
        contract = _FakeContractService(order)
        scheduler = _make_scheduler(monkeypatch, attestation=att, order=order, contract_service=contract)
        scheduler.start()
        await _wait_until(lambda: len(att.calls) >= 1 and len(contract.calls) >= 1)
        await scheduler.stop()

        # First tick failed: no contract batch ran in that cycle.  The second
        # cycle retried the idempotent tick and executed the batch.
        assert len(att.calls) >= 2
        assert contract.calls == [("contract:1", "system:tick")]
        assert order == ["contract"]  # only the successful cycle ran contracts
        assert scheduler.last_tick_stats["attestation"]["ok"] is True

    asyncio.run(scenario())


def test_attestation_failure_leaves_no_contract_side_effect_and_records_stats(monkeypatch) -> None:
    order: list[str] = []

    async def scenario() -> None:
        # Fail every attestation tick: contracts must never run.
        att = _FakeAttestation(fail_times=1_000)
        contract = _FakeContractService(order)
        scheduler = _make_scheduler(monkeypatch, attestation=att, order=order, contract_service=contract)
        scheduler.start()
        await _wait_until(lambda: len(att.calls) >= 2)
        await scheduler.stop()
        assert att.calls and not contract.calls and not order
        assert scheduler.last_attestation_stats["ok"] is False
        assert "simulated attestation tick failure" in scheduler.last_attestation_stats["error"]

    asyncio.run(scenario())


def test_no_attestation_service_keeps_legacy_contract_scheduler_behaviour(monkeypatch) -> None:
    order: list[str] = []

    class _Contract:
        def __init__(self) -> None:
            self.calls = 0

        def run_rules(self, *, contract_id: str, actor_id: str) -> None:
            self.calls += 1
            order.append("contract")

    async def scenario() -> None:
        monkeypatch.setattr(rs_module, "mark_contracts_scheduled", lambda ids: None)
        contract = _Contract()
        scheduler = ContractRuleScheduler(
            contract_service=contract,  # type: ignore[arg-type]
            tick_interval_seconds=0.01,
            batch_size=5,
            bypass_human_gate=True,
        )
        scheduler._fetch_active_contracts_with_rules = lambda *, limit: ["c1"]  # type: ignore[method-assign]
        scheduler.start()
        await _wait_until(lambda: contract.calls >= 2)
        await scheduler.stop()
        assert scheduler.last_attestation_stats == {}
        assert scheduler.last_tick_stats["attestation"] if "attestation" in scheduler.last_tick_stats else True
        assert all(item == "contract" for item in order)

    asyncio.run(scenario())


def test_slow_attestation_tick_does_not_block_other_room_loop(monkeypatch) -> None:
    """A heavy attestation tick runs off the event loop, so another room's
    scheduler can keep advancing while the first room is still working."""

    order: list[str] = []

    async def scenario() -> None:
        slow = _FakeAttestation(delay=0.25)
        fast = _FakeAttestation()
        contract_a = _FakeContractService(order)
        contract_b = _FakeContractService(order)
        scheduler_a = _make_scheduler(monkeypatch, attestation=slow, order=order, contract_service=contract_a)
        scheduler_b = _make_scheduler(
            monkeypatch,
            attestation=fast,
            order=order,
            contract_ids=["contract:b"],
            contract_service=contract_b,
        )
        scheduler_a.start()
        scheduler_b.start()
        started = time.monotonic()
        try:
            await _wait_until(lambda: len(fast.calls) >= 1, timeout=0.20)
            elapsed = time.monotonic() - started
            # Room B's tick finished while room A's 0.25s tick is still in
            # flight (allow generous CI slack while keeping the claim useful).
            assert elapsed < 0.25
        finally:
            await scheduler_b.stop()
            await scheduler_a.stop()

    asyncio.run(scenario())
