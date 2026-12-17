"""Read-only observation mixin for the formal room harness.

All helpers here only SELECT from the room's real SQLite database or compare
state fingerprints; none writes economic/attestation rows.
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from typing import Any, Iterator, Sequence

from ifrontier.infra.sqlite import contracts as contracts_db
from ifrontier.infra.sqlite import db as sqlite_db
from ifrontier.infra.sqlite.ledger import get_snapshot

from room_scenario_utils import diff_snapshots, event_key, snapshot_real_data


class RoomObservationMixin:
    """DB reads, fingerprints and the real-data guard (verification only)."""

    # -- DB reads (verification only; never economic writes) -----------------

    @contextmanager
    def room_scope(self, room: str) -> Iterator[None]:
        token = sqlite_db.room_id_var.set(room)
        try:
            yield
        finally:
            sqlite_db.room_id_var.reset(token)

    def query(self, room: str, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        with self.room_scope(room):
            rows = sqlite_db.get_connection().execute(sql, tuple(params)).fetchall()
        return [dict(row) for row in rows]

    def scalar(self, room: str, sql: str, params: Sequence[Any] = ()) -> Any:
        rows = self.query(room, sql, params)
        return rows[0].values().__iter__().__next__() if rows else None

    def table_exists(self, room: str, table: str) -> bool:
        row = self.query(
            room,
            "SELECT COUNT(*) AS n FROM sqlite_master WHERE type='table' AND name = ?",
            (table,),
        )
        return bool(row and int(row[0]["n"]) > 0)

    def count(self, room: str, table: str, where: str = "", params: Sequence[Any] = ()) -> int:
        if not self.table_exists(room, table):
            return 0
        sql = f"SELECT COUNT(*) AS n FROM {table}"
        if where:
            sql += f" WHERE {where}"
        row = self.query(room, sql, params)
        return int(row[0]["n"]) if row else 0

    def table_counts(self, room: str) -> dict[str, int]:
        rows = self.query(
            room,
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name",
        )
        out: dict[str, int] = {}
        for row in rows:
            name = str(row["name"])
            out[name] = self.count(room, name)
        return out

    def cash(self, room: str, account: str) -> float:
        with self.room_scope(room):
            return float(get_snapshot(account).cash)

    def account_exists(self, room: str, account: str) -> bool:
        rows = self.query(room, "SELECT 1 AS x FROM accounts WHERE account_id = ?", (account,))
        return bool(rows)

    def events(
        self,
        room: str,
        *,
        contract_id: str | None = None,
        member: str | None = None,
        payload_match: Mapping[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        rows = self.query(
            room,
            "SELECT event_id, event_type, occurred_at, payload_json, contract_id "
            "FROM events ORDER BY rowid",
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            if contract_id is not None and str(row.get("contract_id") or "") != contract_id:
                continue
            if member is not None and event_key(row["event_type"]) != event_key(member):
                continue
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except Exception:
                payload = {}
            if payload_match and any(payload.get(k) != v for k, v in payload_match.items()):
                continue
            row["payload"] = payload
            out.append(row)
        return out

    def event_count(self, room: str) -> int:
        return self.count(room, "events")

    def ledger(
        self,
        room: str,
        *,
        account: str | None = None,
        event_id: str | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT entry_id, account_id, asset_type, symbol, delta, event_id, created_at FROM ledger_entries"
        clauses: list[str] = []
        params: list[Any] = []
        if account is not None:
            clauses.append("account_id = ?")
            params.append(account)
        if event_id is not None:
            clauses.append("event_id = ?")
            params.append(event_id)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY rowid"
        return self.query(room, sql, params)

    def contract(self, room: str, contract_id: str) -> dict[str, Any] | None:
        with self.room_scope(room):
            return contracts_db.get_contract_as_dict(contract_id)

    def rule_events(self, room: str, contract_id: str) -> list[dict[str, Any]]:
        rows = self.events(room, contract_id=contract_id, member="contract.rule_executed")
        return rows

    def attestation_counts(self, room: str) -> dict[str, int]:
        names = (
            "attestation_services",
            "attestation_quotes",
            "attestation_cases",
            "attestation_claims",
            "attestation_challenges",
            "attestation_materials",
            "attestation_payments",
            "attestation_adapter_calls",
            "attestation_bond_reservations",
        )
        return {name: self.count(room, name) for name in names}

    def room_state(self, room: str) -> dict[str, Any]:
        """Read-only export of the room's real economic state."""

        accounts = self.query(
            room,
            "SELECT account_id, owner_type, cash FROM accounts ORDER BY account_id",
        )
        ledger = self.query(
            room,
            "SELECT entry_id, account_id, asset_type, symbol, delta, event_id, created_at "
            "FROM ledger_entries ORDER BY rowid",
        )
        events = self.events(room)
        compact_events: list[dict[str, Any]] = []
        for row in events:
            payload = row.get("payload") or {}
            digest = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
            if len(digest) > 220:
                digest = digest[:217] + "..."
            compact_events.append(
                {
                    "event_id": row["event_id"],
                    "event_type": row["event_type"],
                    "occurred_at": row["occurred_at"],
                    "contract_id": row.get("contract_id"),
                    "payload_digest": digest,
                }
            )
        contracts = self.query(
            room,
            "SELECT contract_id, title, kind, status, creator_id, activated_at FROM contracts ORDER BY rowid",
        )
        return {
            "room_id": room,
            "accounts": accounts,
            "ledger": ledger,
            "events": compact_events,
            "contracts": contracts,
            "tables": self.table_counts(room),
            "attestation": self.attestation_counts(room),
        }

    def fingerprint(self, room: str) -> dict[str, Any]:
        """Stable fingerprint for negative ("no callback") checks."""

        return {
            "counts": self.table_counts(room),
            "event_ids": [str(row["event_id"]) for row in self.events(room)],
        }

    # -- real-data guard -----------------------------------------------------

    def assert_real_data_untouched(self) -> None:
        after = snapshot_real_data()
        diff = diff_snapshots(self._real_before, after)
        if any(diff.values()):
            raise AssertionError(
                "formal room test touched the real backend/data files: "
                f"{json.dumps(diff, ensure_ascii=False)}"
            )
