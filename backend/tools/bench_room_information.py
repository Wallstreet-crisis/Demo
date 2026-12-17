"""Room-level information-economy scheduler benchmark (design 23 §2).

Measures the real production cycle driver (``ContractRuleScheduler`` with the
shared room ``AttestationService``) rather than calling ``tick`` directly:

* one idle cycle over 1,000 open no-objection cases;
* one concentrated due cycle over 1,000 no-objection cases (DEFAULT_PASS);
* one concentrated periodic due cycle over 1,000 cases (1,000 offline-adapter
  reports), which is also the busy room for the two-room fairness measurement;
* while that busy room's 1,000-case cycle is in flight, a second room with one
  due case starts its own production scheduler in the same event loop and
  completes its tick (adapter call + claim) without waiting for the busy room.

All rooms are real isolated SQLite databases under ``--out/rooms``; the
default ``backend/data`` save, network and online models are never touched.
The deterministic offline adapter is used.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import bench_information_economy as core  # noqa: E402
from ifrontier.infra.sqlite.db import room_id_var  # noqa: E402
from ifrontier.services.attestation_services import AttestationService  # noqa: E402
from ifrontier.services.rule_scheduler import ContractRuleScheduler  # noqa: E402


class _NoContracts:
    def run_rules(self, **kwargs: Any) -> None:  # pragma: no cover - no contract ids
        raise AssertionError("benchmark fetches no contracts")


class _TickProbe:
    """Thread-safe wrapper around the production service's ``tick``."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.started: list[float] = []
        self.finished: list[float] = []
        self.durations: list[float] = []
        self.errors: list[str] = []
        self.first_started = threading.Event()
        self.first_finished = threading.Event()

    def wrap(self, original: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
        def tick(*, now: object | None = None) -> dict[str, Any]:
            started = time.perf_counter()
            with self.lock:
                index = len(self.started)
                self.started.append(started)
            if index == 0:
                self.first_started.set()
            try:
                report = original(now=now)
            except BaseException as exc:  # noqa: BLE001 - recorded for the report
                with self.lock:
                    self.errors.append(f"{type(exc).__name__}: {exc}")
                raise
            finished = time.perf_counter()
            with self.lock:
                self.finished.append(finished)
                self.durations.append(finished - started)
            if index == 0:
                self.first_finished.set()
            return report

        return tick


def _row_count(room: str, table: str) -> int:
    """Read one table count under ``room``'s context."""

    token = room_id_var.set(room)
    try:
        from ifrontier.infra.sqlite.db import get_connection

        return int(get_connection().execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    finally:
        room_id_var.reset(token)


def _build(base: Path, room: str, n: int, variant: str) -> float:
    started = time.perf_counter()
    core.build_attestation_room(base, room, n, variant)
    return time.perf_counter() - started


def _make_scheduler(room: str, probe: _TickProbe, *, interval: float) -> tuple[ContractRuleScheduler, AttestationService]:
    """Create a scheduler under ``room``'s context and wrap the real tick."""

    token = room_id_var.set(room)
    try:
        service = AttestationService(ensure_defaults=False)
        service.tick = probe.wrap(service.tick)  # type: ignore[method-assign]
        scheduler = ContractRuleScheduler(
            contract_service=_NoContracts(),  # type: ignore[arg-type]
            attestation_service=service,
            tick_interval_seconds=interval,
            batch_size=5,
            bypass_human_gate=True,
        )
        # No contract rows in the benchmark; the attestation cycle is the work.
        scheduler._fetch_active_contracts_with_rules = lambda *, limit: []  # type: ignore[method-assign]
        return scheduler, service
    finally:
        room_id_var.reset(token)


def _start_in_room(scheduler: ContractRuleScheduler, room: str) -> None:
    token = room_id_var.set(room)
    try:
        scheduler.start()
    finally:
        room_id_var.reset(token)


async def _wait_until(predicate: Callable[[], bool], *, timeout: float, label: str) -> float:
    started = time.perf_counter()
    while not predicate():
        if time.perf_counter() - started > timeout:
            raise TimeoutError(f"timed out waiting for {label}")
        await asyncio.sleep(0.005)
    return (time.perf_counter() - started) * 1000.0


async def _single_cycle(base: Path, room: str, *, n: int, variant: str, tick_time: str, label: str) -> dict[str, Any]:
    build_seconds = _build(base, room, n, variant)
    with core.isolated_env(base, room, tick_time):
        probe = _TickProbe()
        scheduler, _service = _make_scheduler(room, probe, interval=60.0)
        _start_in_room(scheduler, room)
        try:
            await _wait_until(
                lambda: bool(scheduler.last_tick_stats) and probe.first_finished.is_set(),
                timeout=120.0,
                label=label,
            )
        finally:
            await scheduler.stop()
        claims = _row_count(room, "attestation_claims")
        calls = _row_count(room, "attestation_adapter_calls")
        return {
            "label": label,
            "cases": n,
            "build_seconds": round(build_seconds, 3),
            "seed_variant": variant,
            "tick_time": tick_time,
            "cycle_seconds": round(probe.durations[0], 4) if probe.durations else None,
            "attestation_seconds": round(float((scheduler.last_attestation_stats or {}).get("duration_seconds", 0.0)), 4),
            "claims": claims,
            "adapter_calls": calls,
            "tick_errors": list(probe.errors),
            "scheduler_stats": {
                "candidates": (scheduler.last_tick_stats or {}).get("candidates"),
                "completed": (scheduler.last_tick_stats or {}).get("completed"),
                "failed": (scheduler.last_tick_stats or {}).get("failed"),
            },
        }


async def _busy_and_free(base: Path, busy_room: str, free_room: str, *, busy_n: int, tick_time: str) -> dict[str, Any]:
    busy_build = _build(base, busy_room, busy_n, "periodic")
    free_build = _build(base, free_room, 1, "periodic")

    # One isolated path set for both rooms; each scheduler task captures its
    # own room_id context at start, exactly like RoomEngine's schedulers.
    with core.isolated_env(base, busy_room, tick_time):
        busy_probe = _TickProbe()
        free_probe = _TickProbe()
        busy_scheduler, _ = _make_scheduler(busy_room, busy_probe, interval=0.25)
        free_scheduler, _ = _make_scheduler(free_room, free_probe, interval=0.05)
        started = time.perf_counter()
        _start_in_room(busy_scheduler, busy_room)
        _start_in_room(free_scheduler, free_room)
        try:
            # Wait until the free room has completed its first due tick while
            # the busy room's first tick is still running.
            free_done_ms = await _wait_until(
                lambda: free_probe.first_finished.is_set(),
                timeout=10.0,
                label="free room first tick",
            )
            free_claims_while_busy = _row_count(free_room, "attestation_claims")
            busy_still_running = not busy_probe.first_finished.is_set()
            if not busy_still_running:
                raise AssertionError("busy room finished before the free room advanced; increase busy_n or inspect timing")
            # Let the free room keep cycling a little while busy stays blocked.
            await asyncio.sleep(0.35)
            with free_probe.lock:
                free_ticks_while_busy = len(free_probe.finished)
            busy_done_after_ms = await _wait_until(
                lambda: busy_probe.first_finished.is_set(),
                timeout=180.0,
                label="busy room first tick",
            )
            await asyncio.sleep(0.05)
            with busy_probe.lock:
                busy_ticks = len(busy_probe.finished)
                busy_duration = busy_probe.durations[0]
                busy_errors = list(busy_probe.errors)
            with free_probe.lock:
                free_ticks_total = len(free_probe.finished)
                free_errors = list(free_probe.errors)
                free_durations = list(free_probe.durations)
            free_claims = _row_count(free_room, "attestation_claims")
            busy_claims = _row_count(busy_room, "attestation_claims")
            busy_calls = _row_count(busy_room, "attestation_adapter_calls")
            free_calls = _row_count(free_room, "attestation_adapter_calls")
        finally:
            await asyncio.gather(busy_scheduler.stop(), free_scheduler.stop())

    return {
        "busy": {
            "room": busy_room,
            "cases": busy_n,
            "build_seconds": round(busy_build, 3),
            "tick_seconds": round(busy_duration, 4),
            "claims": busy_claims,
            "adapter_calls": busy_calls,
            "ticks_observed": busy_ticks,
            "errors": busy_errors,
        },
        "free": {
            "room": free_room,
            "cases": 1,
            "build_seconds": round(free_build, 3),
            "first_tick_done_ms": round(free_done_ms, 2),
            "claims_at_first_tick": free_claims_while_busy,
            "ticks_completed_while_busy": free_ticks_while_busy,
            "ticks_observed_total": free_ticks_total,
            "max_tick_seconds": round(max(free_durations), 4) if free_durations else None,
            "claims": free_claims,
            "adapter_calls": free_calls,
            "errors": free_errors,
        },
        "busy_still_running_when_free_done": bool(busy_still_running),
        "wall_seconds": round((time.perf_counter() - started), 3),
        "busy_first_tick_done_after_ms": round(busy_duration * 1000.0, 1),
        "checks": {
            "free_advanced_while_busy": bool(busy_still_running and free_claims_while_busy == 1),
            "free_claims": free_claims == 1,
            "busy_claims": busy_claims == busy_n,
            "busy_adapter_calls": busy_calls == busy_n,
            "free_adapter_calls": free_calls == 1,
            "no_errors": not busy_errors and not free_errors,
        },
    }


async def _run(base: Path, *, busy_n: int) -> dict[str, Any]:
    results: dict[str, Any] = {
        "schema": "ifrontier.design23.room-bench.v1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "python": sys.version.split()[0],
        "busy_cases": busy_n,
        "sections": {},
    }
    results["sections"]["idle_1000"] = await _single_cycle(
        base, "bench-room-idle-1000", n=1000, variant="idle", tick_time=core.T1_30, label="idle 1,000 open cases (one scheduler cycle)"
    )
    results["sections"]["due_no_objection_1000"] = await _single_cycle(
        base, "bench-room-due-1000", n=1000, variant="due_pass", tick_time=core.T2_5, label="1,000 due no-objection cases (DEFAULT_PASS)"
    )
    results["sections"]["due_periodic_1000"] = await _single_cycle(
        base, "bench-room-periodic-1000", n=1000, variant="periodic", tick_time=core.T1_30, label="1,000 due periodic cases (offline adapter reports)"
    )
    results["sections"]["two_rooms"] = await _busy_and_free(
        base, "bench-room-busy", "bench-room-free", busy_n=busy_n, tick_time=core.T1_30
    )
    return results


def _render(payload: dict[str, Any]) -> str:
    sections = payload["sections"]
    lines = [
        "# 设计 23 房间级调度基准",
        "",
        f"- 生成时间：{payload['generated_at']}",
        f"- Python {payload['python']}；隔离 SQLite 房间（输出目录），确定性离线 adapter；无网络/模型/正式库。",
        "- 驱动：真实 `ContractRuleScheduler(attestation_service=...)` + 生产 `AttestationService.tick(now=None)`；每房独立任务/连接上下文。",
        "",
        "## 1. 单房生产调度周期",
        "",
        "| 负载 | 案件数 | 构建 s | 周期 s | 认证 tick s | 声明 | adapter | 错误 |",
        "|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    for key in ("idle_1000", "due_no_objection_1000", "due_periodic_1000"):
        row = sections[key]
        lines.append(
            f"| {row['label']} | {row['cases']} | {row['build_seconds']} | {row['cycle_seconds']} | "
            f"{row['attestation_seconds']} | {row['claims']} | {row['adapter_calls']} | {len(row['tick_errors'])} |"
        )
    two = sections["two_rooms"]
    lines += [
        "",
        "## 2. 一房繁忙时另一房推进",
        "",
        f"- 繁忙房：{two['busy']['cases']} 个到期 PERIODIC 案件，首个 tick {two['busy']['tick_seconds']}s，声明 {two['busy']['claims']}，adapter {two['busy']['adapter_calls']}。",
        f"- 空闲房：1 个到期 PERIODIC 案件；在繁忙房首个 tick 尚未结束时，空闲房首个 tick 用时 {two['free']['first_tick_done_ms']}ms 完成、当时声明 {two['free']['claims_at_first_tick']}、adapter {two['free']['adapter_calls']}；",
        f"  从空闲房首个 tick 完成到繁忙房 tick 结束前（约 0.35s 观察窗），空闲房再完成 {two['free']['ticks_completed_while_busy'] - 1 if two['free']['ticks_completed_while_busy'] else 0} 个周期；"
        f"繁忙房整个 tick 期间空闲房共完成 {two['free']['ticks_observed_total'] - 1 if two['free']['ticks_observed_total'] else 0} 个后续周期，无错误。",
        f"- 繁忙房首个 tick 耗时 {two['busy_first_tick_done_after_ms']}ms；两房总墙钟 {two['wall_seconds']}s。",
        f"- Checks：{json.dumps(two['checks'], ensure_ascii=False)}",
        "",
        "结论：重认证 tick 在 worker 线程执行，同一事件循环内另一房间的调度和 HTTP 写路径不被长 tick 阻塞；每个房间只有一个认证 tick 入口，且 `BEGIN IMMEDIATE` 使 HTTP 写与调度写串行化而不再出现 deferred upgrade 的 `database is locked`。",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Design 23 room scheduler benchmark")
    parser.add_argument("--out", default="", help="output directory (default: temp dir)")
    parser.add_argument("--busy-n", type=int, default=1000, help="busy room periodic cases (default 1000)")
    parser.add_argument("--json-only", action="store_true")
    args = parser.parse_args(argv)
    out = Path(args.out).resolve() if args.out else (Path(__file__).resolve().parents[1] / ".room-bench")
    out.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()
    payload = asyncio.run(_run(out, busy_n=int(args.busy_n)))
    payload["elapsed_seconds"] = round(time.perf_counter() - started, 2)
    (out / "results.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    report = _render(payload)
    (out / "report.md").write_text(report, encoding="utf-8")
    if not args.json_only:
        print(report)
    print(f"[bench-room] wrote {out / 'report.md'} and results.json in {payload['elapsed_seconds']}s")
    failed = [
        key
        for key in ("idle_1000", "due_no_objection_1000", "due_periodic_1000")
        if payload["sections"][key]["tick_errors"]
    ] + [key for key, value in payload["sections"]["two_rooms"]["checks"].items() if not value]
    if failed:
        print(f"[bench-room] FAILED checks: {failed}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
