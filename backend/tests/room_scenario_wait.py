"""Condition-polling wait mixin for the formal room harness.

Waits poll real DB/HTTP/scheduler conditions; the only fixed sleep is the
negative ``observe_quiet`` helper used to prove a stopped room has no callbacks.
"""
from __future__ import annotations

import time
from typing import Any, Callable, Mapping, Sequence

from ifrontier.app import room_engine


class RoomWaitMixin:
    """Poll conditions with clear timeout diagnostics (no fixed-sleep asserts)."""

    # -- wait helpers (poll conditions, no fixed sleeps) ---------------------

    def wait_until(
        self,
        predicate: Callable[[], Any],
        *,
        timeout: float = 20.0,
        interval: float = 0.2,
        description: str = "condition",
    ) -> Any:
        """Poll ``predicate`` until truthy; clear timeout error with last state."""

        deadline = time.monotonic() + float(timeout)
        last_exc: BaseException | None = None
        last_value: Any = None
        while True:
            try:
                value = predicate()
            except Exception as exc:  # noqa: BLE001 - reported on timeout
                last_exc = exc
                value = None
            else:
                if value:
                    return value
                last_value = value
            if time.monotonic() >= deadline:
                detail = f"last_value={last_value!r}"
                if last_exc is not None:
                    detail += f", last_error={type(last_exc).__name__}: {last_exc}"
                raise AssertionError(
                    f"timed out after {float(timeout):.1f}s waiting for {description} ({detail})"
                )
            time.sleep(interval)

    def wait_for_event(
        self,
        room: str,
        member: str,
        *,
        contract_id: str | None = None,
        payload_match: Mapping[str, Any] | None = None,
        timeout: float = 20.0,
        description: str | None = None,
    ) -> dict[str, Any]:
        return self.wait_until(
            lambda: (
                self.events(
                    room,
                    contract_id=contract_id,
                    member=member,
                    payload_match=payload_match,
                )
                or None
            ),
            timeout=timeout,
            description=description
            or f"{member} event in room {room}"
            + (f" for contract {contract_id}" if contract_id else ""),
        )[0]

    def wait_for_event_count(
        self,
        room: str,
        member: str,
        count: int,
        *,
        contract_id: str | None = None,
        timeout: float = 20.0,
        description: str | None = None,
    ) -> list[dict[str, Any]]:
        def _check() -> list[dict[str, Any]] | None:
            found = self.events(room, contract_id=contract_id, member=member)
            return found if len(found) >= count else None

        return self.wait_until(
            _check,
            timeout=timeout,
            description=description
            or f"at least {count} {member} event(s) in room {room}",
        )

    def wait_for_contract_status(
        self,
        room: str,
        contract_id: str,
        statuses: str | Sequence[str],
        *,
        timeout: float = 20.0,
    ) -> dict[str, Any]:
        wanted = {statuses} if isinstance(statuses, str) else set(statuses)

        def _check() -> dict[str, Any] | None:
            row = self.contract(room, contract_id)
            if row is not None and str(row.get("status")) in wanted:
                return row
            return None

        return self.wait_until(
            _check,
            timeout=timeout,
            description=f"contract {contract_id} status in {sorted(wanted)} (room {room})",
        )

    def wait_for_cash(
        self,
        room: str,
        account: str,
        expected: float,
        *,
        tolerance: float = 1e-6,
        timeout: float = 20.0,
    ) -> float:
        def _check() -> float | None:
            value = self.cash(room, account)
            return value if abs(value - float(expected)) <= tolerance else None

        return self.wait_until(
            _check,
            timeout=timeout,
            description=f"cash of {account} == {expected} (room {room})",
        )

    def wait_for_count(
        self,
        room: str,
        table: str,
        count: int,
        *,
        where: str = "",
        params: Sequence[Any] = (),
        timeout: float = 20.0,
        description: str | None = None,
    ) -> int:
        def _check() -> int | None:
            value = self.count(room, table, where, params)
            return value if value >= int(count) else None

        return self.wait_until(
            _check,
            timeout=timeout,
            description=description or f"{table} count >= {count} (room {room})",
        )

    def wait_for_claim_count(
        self,
        room: str,
        count: int,
        *,
        case_id: str | None = None,
        timeout: float = 20.0,
    ) -> list[dict[str, Any]]:
        where = "case_id = ?" if case_id else ""
        params: Sequence[Any] = (case_id,) if case_id else ()

        def _check() -> list[dict[str, Any]] | None:
            rows = self.query(
                room,
                "SELECT claim_id, case_id, conclusion, version, statement_kind, root_claim_id "
                "FROM attestation_claims"
                + (f" WHERE {where}" if where else "")
                + " ORDER BY rowid",
                params,
            )
            return rows if len(rows) >= int(count) else None

        return self.wait_until(
            _check,
            timeout=timeout,
            description=f"attestation claims >= {count}"
            + (f" for case {case_id}" if case_id else "")
            + f" (room {room})",
        )

    def wait_for_adapter_calls(
        self,
        room: str,
        count: int,
        *,
        case_id: str | None = None,
        timeout: float = 20.0,
    ) -> int:
        where = "case_id = ?" if case_id else ""
        params: Sequence[Any] = (case_id,) if case_id else ()

        def _check() -> int | None:
            value = self.count(room, "attestation_adapter_calls", where, params)
            return value if value >= int(count) else None

        return self.wait_until(
            _check,
            timeout=timeout,
            description=f"attestation adapter calls >= {count}"
            + (f" for case {case_id}" if case_id else "")
            + f" (room {room})",
        )

    def wait_for_case_status(
        self,
        room: str,
        case_id: str,
        statuses: str | Sequence[str],
        *,
        timeout: float = 20.0,
    ) -> dict[str, Any]:
        wanted = {statuses} if isinstance(statuses, str) else set(statuses)

        def _check() -> dict[str, Any] | None:
            rows = self.query(
                room,
                "SELECT case_id, status, guarantee_reserved, close_at FROM attestation_cases WHERE case_id = ?",
                (case_id,),
            )
            if rows and str(rows[0].get("status")) in wanted:
                return rows[0]
            return None

        return self.wait_until(
            _check,
            timeout=timeout,
            description=f"attestation case {case_id} status in {sorted(wanted)} (room {room})",
        )

    def wait_for_attestation_tick(
        self,
        room: str,
        *,
        timeout: float = 20.0,
    ) -> dict[str, Any]:
        """Wait until the room's production scheduler completed an attestation cycle."""

        engine = room_engine.room_manager.get_room_engine(room)
        if engine is None or engine.contract_scheduler is None:
            raise AssertionError(f"room {room} has no running contract/attestation scheduler")
        scheduler = engine.contract_scheduler

        def _check() -> dict[str, Any] | None:
            stats = getattr(scheduler, "last_attestation_stats", None)
            if not stats or not stats.get("ok"):
                return None
            return stats

        return self.wait_until(
            _check,
            timeout=timeout,
            description=f"production attestation cycle in room {room}",
        )

    def wait_for_next_attestation_tick(
        self,
        room: str,
        *,
        timeout: float = 20.0,
        after: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Wait for a *fresh* production attestation cycle after ``after``.

        ``last_attestation_stats`` is replaced by a new dict each cycle, so
        object identity distinguishes a cycle that finished after the snapshot
        from the one that was already visible.
        """

        engine = room_engine.room_manager.get_room_engine(room)
        if engine is None or engine.contract_scheduler is None:
            raise AssertionError(f"room {room} has no running contract/attestation scheduler")
        scheduler = engine.contract_scheduler
        previous = after if after is not None else getattr(scheduler, "last_attestation_stats", None)

        def _check() -> dict[str, Any] | None:
            stats = getattr(scheduler, "last_attestation_stats", None)
            if not stats or not stats.get("ok"):
                return None
            if previous is not None and stats is previous:
                return None
            return stats

        return self.wait_until(
            _check,
            timeout=timeout,
            description=f"a fresh production attestation cycle in room {room}",
        )

    def observe_quiet(self, room: str, *, seconds: float = 2.5) -> tuple[dict[str, Any], dict[str, Any]]:
        """Negative check: let at least two scheduler intervals pass, compare state.

        This is the only helper that sleeps for a fixed duration; it is used to
        prove that a stopped room produces no background callbacks / ledger
        changes after ``stop_room``.
        """

        before = self.fingerprint(room)
        time.sleep(float(seconds))
        after = self.fingerprint(room)
        return before, after
