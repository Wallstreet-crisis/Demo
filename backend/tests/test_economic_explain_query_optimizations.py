"""P0/P7 correctness tests for the targeted explanation read paths.

The performance smoke test proves the scan profile; this file pins semantic
parity with the previous full-table implementations on the same SQLite
snapshot:

* ``explain_settlement_event`` (events looked up by payload
  ``settlement_event_id``) covers normal receipts, manual/legacy receipts,
  every persisted event-type spelling, numeric/boolean/object settlement ids,
  malformed or non-dict payload JSON, missing keys, historical ``as_of`` and
  cross-room isolation;
* account-period economic time maps, rights and contract lookup
  (``explain_account_period`` / ``compare_account_paths``) cover historical
  cutoffs, legacy/duplicate settlement ids, malformed events, weird party JSON
  and non-ASCII account ids;
* the account report's SQL contract inventory matches the original full scan
  on malformed/non-list/dict/escaped party JSON, including ``parse_errors``;
* cross-contract condition reads (``contract.status:`` / ``contract.runs:``)
  use targeted contract events without changing readings;
* missing indexes fall back to plain scans with identical results.

"Legacy" is implemented by monkeypatching the new targeted helpers back to the
old full-table loaders on the same room, so each assertion compares two
implementations over identical rows.
"""

from __future__ import annotations

import json
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
TOOLS = ROOT / "tools"
for _path in (SRC, TOOLS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import bench_economic_explain as bench  # noqa: E402
import ifrontier.services.account_report as account_report_mod  # noqa: E402
import ifrontier.services.explanations.accounts as accounts_mod  # noqa: E402
import ifrontier.services.explanations.contracts as contracts_mod  # noqa: E402
import ifrontier.services.explanations.sources as sources_mod  # noqa: E402
from ifrontier.infra.sqlite.db import get_connection  # noqa: E402
from ifrontier.infra.sqlite.event_store import SqliteEventStore  # noqa: E402
from ifrontier.infra.sqlite.ledger import create_account  # noqa: E402
from ifrontier.infra.sqlite.schema import init_schema  # noqa: E402
from ifrontier.services.account_report import (  # noqa: E402
    _contract_candidate_rows,
    _contract_inventory,
    _contract_inventory_full_scan,
    build_account_report,
)
from ifrontier.services.contracts import ContractService  # noqa: E402
from ifrontier.services.economic_explain import (  # noqa: E402
    compare_account_paths,
    explain_account_period,
    explain_contract_execution,
    explain_settlement_event,
)
from ifrontier.services.explanations.accounts import (  # noqa: E402
    _account_rights_view,
    _contracts_involving_account,
    _event_economic_time_maps,
    _event_economic_time_maps_for_event_ids,
)
from ifrontier.services.explanations.conditions import _resolve_condition_reads  # noqa: E402
from ifrontier.services.explanations.sources import (  # noqa: E402
    _all_right_events,
    _load_all_events,
    _load_contract_events,
    _norm,
    _query_events_by_settlement_event_id,
    _right_events_for_account,
)

T0 = "2026-01-01T00:00:00+00:00"
T1 = "2026-01-01T01:00:00+00:00"
T2 = "2026-01-01T02:00:00+00:00"
T3 = "2026-01-01T03:00:00+00:00"
T4 = "2026-01-01T04:00:00+00:00"
T5 = "2026-01-01T05:00:00+00:00"
T6 = "2026-01-01T06:00:00+00:00"
T7 = "2026-01-01T07:00:00+00:00"
T8 = "2026-01-01T08:00:00+00:00"
EARLY = "2025-12-31T23:00:00+00:00"


@contextmanager
def _legacy_explanations(monkeypatch):
    """Force the previous full-table loaders for one block."""

    monkeypatch.setattr(
        contracts_mod,
        "_query_events_by_settlement_event_id",
        lambda sid: sources_mod._load_all_events(),
    )
    monkeypatch.setattr(
        accounts_mod,
        "_event_economic_time_maps_for_event_ids",
        lambda ids: accounts_mod._event_economic_time_maps(),
    )
    monkeypatch.setattr(
        accounts_mod,
        "_right_events_for_account",
        lambda account: sources_mod._all_right_events(),
    )
    monkeypatch.setattr(
        account_report_mod,
        "_contract_candidate_rows",
        lambda conn, account_id: None,
    )
    monkeypatch.setattr(
        account_report_mod,
        "_contract_inventory",
        lambda conn, account_id, candidates=None: account_report_mod._contract_inventory_full_scan(
            conn, account_id
        ),
    )
    yield


def _insert_event(
    conn,
    event_id: str,
    event_type: str,
    occurred_at: str,
    payload,
    *,
    contract_id: str | None = None,
) -> None:
    payload_json = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    conn.execute(
        "INSERT INTO events(event_id, event_type, occurred_at, payload_json, actor_json, "
        "actor_user_id, contract_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            event_id,
            event_type,
            occurred_at,
            payload_json,
            json.dumps({"user_id": "user:alice"}, ensure_ascii=False),
            "user:alice",
            contract_id,
        ),
    )


def _insert_ledger(
    conn,
    entry_id: str,
    account_id: str,
    event_id: str,
    delta: float,
    *,
    asset_type: str = "CASH",
    symbol: str = "CASH",
    created_at: str = T1,
) -> None:
    conn.execute(
        "INSERT INTO ledger_entries(entry_id, account_id, asset_type, symbol, delta, event_id, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (entry_id, account_id, asset_type, symbol, float(delta), event_id, created_at),
    )


def _insert_contract(
    conn,
    contract_id: str,
    *,
    status: str = "ACTIVE",
    creator: str | None = None,
    parties: str | None = "[]",
    required: str | None = "[]",
    invited: str | None = "[]",
    signed: str | None = "[]",
) -> None:
    conn.execute(
        "INSERT INTO contracts(contract_id, kind, title, terms_json, status, created_at, updated_at, "
        "parties_json, required_signers_json, participation_mode, has_rules, trigger_policy_json, "
        "rule_state_json, signed_parties_json, invited_parties_json, creator_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            contract_id,
            "RULES",
            f"test {contract_id}",
            "{}",
            status,
            T0,
            T0,
            parties,
            required,
            "OPEN",
            0,
            "{}",
            "{}",
            signed,
            invited,
            creator,
        ),
    )


def _insert_right_event(
    conn,
    event_id: str,
    credential_id: str,
    *,
    event_type: str = "TRANSFERRED",
    from_holder: str | None = None,
    to_holder: str | None = None,
    holder_id: str | None = None,
    actor_id: str | None = None,
    occurred_at: str = T1,
    version: int = 1,
) -> None:
    conn.execute(
        "INSERT INTO right_events(event_id, credential_id, event_type, from_holder, to_holder, "
        "holder_id, version, occurred_at, actor_id, payload_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            event_id,
            credential_id,
            event_type,
            from_holder,
            to_holder,
            holder_id,
            version,
            occurred_at,
            actor_id,
            "{}",
        ),
    )


def _make_room(base: Path, prefix: str) -> str:
    return f"{prefix}-{uuid4().hex[:10]}"


# ---------------------------------------------------------------------------
# 1. explain_settlement_event: targeted lookup vs legacy full scan
# ---------------------------------------------------------------------------


def test_settlement_event_targeted_lookup_matches_legacy_on_legacy_payloads(tmp_path, monkeypatch):
    base = tmp_path / "rooms"
    room = _make_room(base, "settle-parity")
    with bench.isolated_env(base, room, bench.REFERENCE_NOW):
        init_schema()
        for account, cash in (("user:alice", 10000.0), ("user:bob", 0.0)):
            create_account(account, owner_type="user", initial_cash=cash)

        conn = get_connection()

        # --- a real execution through the real services (full contract path) --
        service = ContractService(SqliteEventStore())
        rule = {
            "rule_id": "r1",
            "schedule": {"type": "once"},
            "condition": True,
            "actions": {
                "transfers": [
                    {
                        "from": "user:alice",
                        "to": "user:bob",
                        "asset_type": "CASH",
                        "symbol": "CASH",
                        "quantity": 5.0,
                    }
                ]
            },
        }
        cid = service.create_contract(
            kind="RULES",
            title="settlement parity",
            terms={"rules": [rule]},
            parties=["user:alice", "user:bob"],
            required_signers=["user:alice", "user:bob"],
            actor_id="user:alice",
        )
        service.sign_contract(contract_id=cid, signer="user:alice")
        service.sign_contract(contract_id=cid, signer="user:bob")
        service.activate_contract(contract_id=cid, actor_id="user:alice")
        service.run_rules(contract_id=cid, actor_id="user:alice")
        real_row = conn.execute(
            "SELECT payload_json FROM events WHERE contract_id = ? "
            "AND lower(event_type) LIKE '%rule_executed%' ORDER BY rowid LIMIT 1",
            (cid,),
        ).fetchone()
        real_sid = str(json.loads(real_row["payload_json"])["settlement_event_id"])

        # --- synthetic legacy receipts (no contract row -> limited view) -----
        # Each receipt has two ledger legs so the observer's own leg is paired.
        cases = [
            # (event_id, event_type, occurred_at, payload, lookup_id)
            (
                "evt-lower-dot",
                "contract.rule_executed",
                T1,
                {"settlement_event_id": "sid-legacy-1", "rule_id": "r1", "executed": True},
                "sid-legacy-1",
            ),
            (
                "evt-underscore-caps",
                "CONTRACT_RULE_EXECUTED",
                T1,
                {"settlement_event_id": "sid-legacy-2", "rule_id": "r1", "executed": True},
                "sid-legacy-2",
            ),
            (
                "evt-settled",
                "EventType.CONTRACT_SETTLED",
                T1,
                {"settlement_event_id": "sid-legacy-3", "settled_at": T1},
                "sid-legacy-3",
            ),
            (
                "evt-defaulted",
                "EventType.CONTRACT_DEFAULTED",
                T1,
                {"settlement_event_id": "sid-legacy-4", "defaulted_at": T1, "fill_ratio": 0.0},
                "sid-legacy-4",
            ),
            (
                "evt-numeric-sid",
                "EventType.CONTRACT_RULE_EXECUTED",
                T1,
                {"settlement_event_id": 12345, "rule_id": "r1", "executed": True},
                "12345",
            ),
            (
                "evt-boolean-sid",
                "EventType.CONTRACT_RULE_EXECUTED",
                T1,
                {"settlement_event_id": True, "rule_id": "r1", "executed": True},
                "True",
            ),
            (
                "evt-object-sid",
                "EventType.CONTRACT_RULE_EXECUTED",
                T1,
                {"settlement_event_id": {"a": 1}, "rule_id": "r1", "executed": True},
                str({"a": 1}),
            ),
            # Malformed / non-dict / missing key: legacy matching is empty and
            # the limited view must still be byte-identical.
            (
                "evt-malformed-payload",
                "EventType.CONTRACT_RULE_EXECUTED",
                T1,
                "not-json{",
                "sid-malformed",
            ),
            (
                "evt-list-payload",
                "EventType.CONTRACT_RULE_EXECUTED",
                T1,
                "[1, 2, 3]",
                "sid-list",
            ),
            (
                "evt-missing-key",
                "EventType.CONTRACT_SETTLED",
                T1,
                {"rule_id": "r1"},
                "sid-missing-key",
            ),
        ]
        for index, (_event_id, _etype, _at, _payload, lookup_id) in enumerate(cases):
            _insert_ledger(conn, f"leg-a-{index}", "user:alice", lookup_id, -5.0)
            _insert_ledger(conn, f"leg-b-{index}", "user:bob", lookup_id, 5.0)
        for event_id, event_type, occurred_at, payload, _lookup_id in cases:
            _insert_event(conn, event_id, event_type, occurred_at, payload)

        # An as_of cutoff before all synthetic receipts: hidden receipts must
        # produce exactly the legacy limited view (no event hint).
        visible_sid = cases[0][4]
        for as_of in (None, EARLY, T2):
            for case in cases:
                lookup_id = case[4]
                new = explain_settlement_event(
                    lookup_id, observer="user:alice", as_of=as_of
                )
                with _legacy_explanations(monkeypatch):
                    old = explain_settlement_event(
                        lookup_id, observer="user:alice", as_of=as_of
                    )
                assert new == old, (lookup_id, as_of)
            # Real receipt: full contract path (visible for None/T2, hidden for EARLY).
            new_real = explain_settlement_event(real_sid, observer="user:alice", as_of=as_of)
            with _legacy_explanations(monkeypatch):
                old_real = explain_settlement_event(real_sid, observer="user:alice", as_of=as_of)
            assert new_real == old_real, ("real", as_of)
        assert explain_settlement_event(real_sid, observer="user:alice")["status"] == "ok"
        assert explain_settlement_event(visible_sid, observer="user:alice")["status"] == "ok_limited"
        hidden = explain_settlement_event(visible_sid, observer="user:alice", as_of=EARLY)
        assert hidden["status"] == "ok_limited" and hidden["execution"] is None
        # The object-id receipt is only found through the full-scan fallback.
        assert explain_settlement_event(str({"a": 1}), observer="user:alice")["execution"]["kind"] == "limited_receipt"
        # The boolean id lookup is served by the indexed CAST(... AS TEXT) path.
        bool_view = explain_settlement_event("True", observer="user:alice")
        assert bool_view["status"] == "ok_limited"
        assert bool_view["execution"]["executed"] is True

        # --- direct helper parity -------------------------------------------
        def legacy_filter(sid: str):
            return [
                event
                for event in _load_all_events()
                if str((event.get("payload") or {}).get("settlement_event_id") or "") == sid
            ]

        for lookup_id in ("sid-legacy-1", "sid-legacy-2", "sid-legacy-3", "12345", "True", "sid-missing-key", "sid-malformed", "sid-list"):
            targeted = _query_events_by_settlement_event_id(lookup_id)
            expected = legacy_filter(lookup_id)
            assert [e["event_id"] for e in targeted] == [e["event_id"] for e in expected], lookup_id

        # --- index absent: same results through the plain SQL scan ----------
        conn.execute("DROP INDEX IF EXISTS idx_events_settlement_event_id")
        conn.commit()
        for lookup_id in ("sid-legacy-1", "sid-legacy-2", "12345", "True", str({"a": 1}), "sid-missing-key"):
            new = explain_settlement_event(lookup_id, observer="user:alice")
            with _legacy_explanations(monkeypatch):
                old = explain_settlement_event(lookup_id, observer="user:alice")
            assert new == old, ("no-index", lookup_id)


def test_settlement_lookup_is_room_scoped(tmp_path):
    base = tmp_path / "rooms"
    amounts = {"room-a": 7.0, "room-b": 11.0}
    results = {}
    for room, amount in amounts.items():
        with bench.isolated_env(base, room, bench.REFERENCE_NOW):
            init_schema()
            for account, cash in (("user:alice", 10000.0), ("user:bob", 0.0)):
                create_account(account, owner_type="user", initial_cash=cash)
            conn = get_connection()
            with conn:
                _insert_event(
                    conn,
                    "evt-shared",
                    "EventType.CONTRACT_RULE_EXECUTED",
                    T1,
                    {"settlement_event_id": "shared-sid", "rule_id": "r1", "executed": True},
                )
                _insert_ledger(conn, "leg-a", "user:alice", "shared-sid", -amount)
                _insert_ledger(conn, "leg-b", "user:bob", "shared-sid", amount)
            if room == "room-b":
                # One room without the index must still agree.
                conn.execute("DROP INDEX IF EXISTS idx_events_settlement_event_id")
                conn.commit()
            events = _query_events_by_settlement_event_id("shared-sid")
            assert [e["event_id"] for e in events] == ["evt-shared"]
            assert [e["payload"]["settlement_event_id"] for e in events] == ["shared-sid"]
            results[room] = explain_settlement_event("shared-sid", observer="user:alice")

    assert results["room-a"]["actual"]["own_cash_delta"] == pytest.approx(-7.0)
    assert results["room-b"]["actual"]["own_cash_delta"] == pytest.approx(-11.0)
    # Re-open room A: the room-B event/ledger rows never leak into it.
    with bench.isolated_env(base, "room-a", bench.REFERENCE_NOW):
        again = explain_settlement_event("shared-sid", observer="user:alice")
    assert again == results["room-a"]


# ---------------------------------------------------------------------------
# 2. account period / comparison parity on the benchmark-shaped room
# ---------------------------------------------------------------------------


def test_account_period_and_compare_match_legacy_on_benchmark_room(tmp_path, monkeypatch):
    base = tmp_path / "rooms"
    room = _make_room(base, "period-parity")
    with bench.isolated_env(base, room, bench.REFERENCE_NOW):
        info = bench.build_benchmark_room(base, room, 1000)
        m = info["measured"]
        payer = m["payer"]
        observer = m["observer"]
        baselines = [
            {
                "label": "no deals",
                "opening_cash": m["expected_opening_cash"],
                "flows": [],
                "assumptions": ["no deals"],
            },
            {
                "label": "half deals",
                "opening_cash": m["expected_opening_cash"],
                "flows": [{"label": "half", "delta": -7000.0}],
            },
        ]

        def calls():
            return {
                "full": explain_account_period(payer, observer=observer),
                "window": explain_account_period(
                    payer,
                    observer=observer,
                    from_at=m["window_from"],
                    to_at=m["window_to"],
                ),
                "as_of": explain_account_period(
                    payer, observer=observer, as_of=m["window_from"]
                ),
                "no_report": explain_account_period(
                    payer, observer=observer, include_account_report=False
                ),
                "compare": compare_account_paths(
                    payer, observer=observer, baselines=baselines
                ),
                "compare_window": compare_account_paths(
                    payer,
                    observer=observer,
                    from_at=m["window_from"],
                    to_at=m["window_to"],
                    baselines=baselines,
                ),
            }

        indexed = calls()
        with _legacy_explanations(monkeypatch):
            legacy = calls()
        for name in indexed:
            assert indexed[name] == legacy[name], name

        # Targeted time maps equal the full maps restricted to the lookup ids.
        ledger_ids = [
            entry.get("event_id") for entry in bench._ledger_entries_for_account(payer)
        ]
        target_by_event, target_by_settlement = _event_economic_time_maps_for_event_ids(
            ledger_ids
        )
        full_by_event, full_by_settlement = _event_economic_time_maps()
        ids_set = set(ledger_ids)
        assert target_by_event == {
            key: value for key, value in full_by_event.items() if key in ids_set
        }
        assert target_by_settlement == {
            key: value for key, value in full_by_settlement.items() if key in ids_set
        }

        # Targeted rights lookup equals the full table filtered by account.
        targeted_rights = _right_events_for_account(payer)
        legacy_rights = [
            row
            for row in _all_right_events()
            if any(
                _norm(row.get(field)) == payer
                for field in ("from_holder", "to_holder", "holder_id", "actor_id")
            )
        ]
        assert [row["event_id"] for row in targeted_rights] == [
            row["event_id"] for row in legacy_rights
        ]

        # Contracts: candidate path equals the original full scan.
        targeted_contracts = _contracts_involving_account(payer)
        with monkeypatch.context() as patch:
            patch.setattr(
                account_report_mod,
                "_contract_candidate_rows",
                lambda conn, account_id: None,
            )
            legacy_contracts = _contracts_involving_account(payer)
        assert targeted_contracts == legacy_contracts
        assert len(targeted_contracts) == m["n_payer_deals"] + info["live_contract_count"]

        # Missing indexes: identical results through the scan fallbacks.
        conn = get_connection()
        for index_name in (
            "idx_events_settlement_event_id",
            "idx_right_events_from_holder_norm",
            "idx_right_events_to_holder_norm",
            "idx_right_events_holder_id_norm",
            "idx_right_events_actor_id_norm",
            "idx_right_events_non_ascii",
            "idx_contracts_party_json_errors",
            "idx_contracts_party_json_escaped",
        ):
            conn.execute(f"DROP INDEX IF EXISTS {index_name}")
        conn.commit()
        fallback = calls()
        for name in fallback:
            assert fallback[name] == legacy[name], name
        init_schema()
        restored = calls()
        for name in restored:
            assert restored[name] == legacy[name], name


# ---------------------------------------------------------------------------
# 3. event time maps: historical / corrupt / multi-event settlement links
# ---------------------------------------------------------------------------


def test_event_time_maps_targeted_match_legacy_on_corrupt_links(tmp_path, monkeypatch):
    base = tmp_path / "rooms"
    room = _make_room(base, "maps-parity")
    with bench.isolated_env(base, room, bench.REFERENCE_NOW):
        init_schema()
        create_account("user:alice", owner_type="user", initial_cash=10000.0)
        create_account("user:bob", owner_type="user", initial_cash=0.0)
        conn = get_connection()
        with conn:
            # 1) ledger event_id is an event_id -> by_event match
            _insert_event(conn, "e1", "EventType.CONTRACT_RULE_EXECUTED", T2, {"settlement_event_id": "sid-1"})
            # 2) ledger event_id is a settlement_event_id linked by two events;
            #    the earlier occurred_at must win (insert the later one first).
            _insert_event(conn, "e2-late", "EventType.CONTRACT_RULE_EXECUTED", T3, {"settlement_event_id": "sid-2"})
            _insert_event(conn, "e2-early", "EventType.CONTRACT_SETTLED", T1, {"settlement_event_id": "sid-2"})
            # 3) one linked event has an unparsable occurred_at, one is valid.
            _insert_event(conn, "e3-bad-time", "EventType.CONTRACT_RULE_EXECUTED", "not-a-time", {"settlement_event_id": "sid-3"})
            _insert_event(conn, "e3-good-time", "EventType.CONTRACT_RULE_EXECUTED", T4, {"settlement_event_id": "sid-3"})
            # 4) Z-suffixed legacy timestamp and a numeric settlement id.
            _insert_event(conn, "e4-z", "EventType.CONTRACT_RULE_EXECUTED", "2026-01-01T03:00:00Z", {"settlement_event_id": "sid-4"})
            _insert_event(conn, "e5-num", "EventType.CONTRACT_RULE_EXECUTED", T5, {"settlement_event_id": 123})
            # 6) event_id match takes precedence over a settlement link.
            _insert_event(conn, "sid-5", "EventType.CONTRACT_RULE_EXECUTED", T0, {})
            _insert_event(conn, "e6-link", "EventType.CONTRACT_RULE_EXECUTED", T6, {"settlement_event_id": "sid-5"})
            # 7) malformed payload JSON on an event whose event_id is in ledger.
            _insert_event(conn, "e7-malformed", "EventType.CONTRACT_RULE_EXECUTED", T7, "not-json{")
            # 8) non-dict payload JSON.
            _insert_event(conn, "e8-list", "EventType.CONTRACT_RULE_EXECUTED", T8, "[1,2]")
            # 9) object settlement id: Python str() repr is not indexable, so
            #    the unresolved ledger id triggers the full-map fallback.
            _insert_event(conn, "e9-object", "EventType.CONTRACT_RULE_EXECUTED", T8, {"settlement_event_id": {"a": 1}})

            _insert_ledger(conn, "l1", "user:alice", "e1", -1.0)
            _insert_ledger(conn, "l2", "user:alice", "sid-2", -1.0)
            _insert_ledger(conn, "l3", "user:alice", "sid-3", -1.0)
            _insert_ledger(conn, "l4", "user:alice", "sid-4", -1.0)
            _insert_ledger(conn, "l5", "user:alice", "123", -1.0)
            _insert_ledger(conn, "l6", "user:alice", "sid-5", -1.0)
            _insert_ledger(conn, "l7", "user:alice", "e7-malformed", -1.0)
            _insert_ledger(conn, "l8", "user:alice", "e8-list", -1.0)
            _insert_ledger(conn, "l9", "user:alice", "unlinked-id", -1.0)
            _insert_ledger(conn, "l10", "user:alice", str({"a": 1}), -1.0)

        ledger_ids = [
            entry.get("event_id") for entry in bench._ledger_entries_for_account("user:alice")
        ]
        target_event, target_settlement = _event_economic_time_maps_for_event_ids(ledger_ids)
        full_event, full_settlement = _event_economic_time_maps()
        ids_set = set(ledger_ids)
        for key in ids_set:
            assert target_event.get(key) == full_event.get(key), key
            assert target_settlement.get(key) == full_settlement.get(key), key
        assert target_settlement["sid-2"][0] == T1  # earliest event wins
        assert target_settlement["sid-3"][0] == T4  # invalid time skipped
        assert target_event["sid-5"][0] == T0  # event_id beats settlement link
        assert target_settlement[str({"a": 1})][0] == T8  # object-id fallback

        for kwargs in (
            {},
            {"from_at": T2, "to_at": T6},
            {"as_of": T4},
            {"as_of": EARLY},
        ):
            new = explain_account_period("user:alice", observer="user:alice", **kwargs)
            with _legacy_explanations(monkeypatch):
                old = explain_account_period("user:alice", observer="user:alice", **kwargs)
            assert new == old, kwargs


# ---------------------------------------------------------------------------
# 4. contracts / rights / account report with malformed or weird rows
# ---------------------------------------------------------------------------


def test_contract_inventory_and_involving_contracts_match_full_scan(tmp_path, monkeypatch):
    base = tmp_path / "rooms"
    room = _make_room(base, "contracts-parity")
    with bench.isolated_env(base, room, bench.REFERENCE_NOW):
        init_schema()
        create_account("user:alice", owner_type="user", initial_cash=1000.0)
        create_account("user:bob", owner_type="user", initial_cash=0.0)
        conn = get_connection()
        with conn:
            # creator match with whitespace/case and a non-canonical status
            _insert_contract(
                conn,
                "c1",
                status=" active ",
                creator=" User:Alice ",
                parties="[]",
            )
            # list match; one dict plus one string item
            _insert_contract(
                conn,
                "c2",
                creator="user:other",
                parties='["user:alice", {"party_id": "user:bob"}]',
            )
            # uppercase signer match
            _insert_contract(
                conn,
                "c3",
                creator="user:other",
                parties='["user:bob"]',
                required='["USER:ALICE"]',
            )
            # prefix only: must NOT be involved
            _insert_contract(
                conn,
                "c4",
                creator=None,
                parties='["user:alice:extra"]',
            )
            # malformed JSON: one parse error, no token
            _insert_contract(conn, "c5", status="DRAFT", creator=None, parties="not-json[")
            # non-list + malformed: two parse errors
            _insert_contract(
                conn,
                "c6",
                status="SETTLED",
                creator=None,
                parties="{}",
                signed="not-json",
                required=None,
            )
            # JSON escape of an ASCII letter: decoded match; parts of the raw
            # text do not contain "user:alice" (forces the full-scan fallback).
            _insert_contract(
                conn,
                "c7",
                creator=None,
                parties='["user:\\u0061lice"]',
            )
            # dict-key match (inventory only; legacy _contracts_involving_account
            # stringifies dict items and therefore does not match it)
            _insert_contract(
                conn,
                "c8",
                creator=None,
                parties='[{"party_id": "user:alice"}]',
            )
            _insert_contract(
                conn,
                "c9",
                creator=None,
                parties='[{"actor_id": "user:alice"}]',
            )
            _insert_contract(
                conn,
                "c10",
                creator=None,
                parties='[{"id": "user:alice"}]',
            )
            # creator match with NULL party fields
            _insert_contract(
                conn,
                "c11",
                status="SETTLED",
                creator="user:alice",
                parties=None,
                required=None,
                invited=None,
                signed=None,
            )
            # whitespace inside the JSON string and a non-string scalar list
            _insert_contract(
                conn,
                "c12",
                creator=None,
                parties='[" user:alice ", null, 123, true]',
            )
            # non-ASCII account id
            _insert_contract(
                conn,
                "c13",
                creator="用户:甲",
                parties='["用户:甲"]',
                status="ACTIVE",
            )

        def _check(account_id: str) -> None:
            sql_inventory = _contract_inventory(conn, account_id)
            full_inventory = _contract_inventory_full_scan(conn, account_id)
            assert sql_inventory == full_inventory, account_id
            new_rows = _contracts_involving_account(account_id)
            with monkeypatch.context() as patch:
                patch.setattr(
                    account_report_mod,
                    "_contract_candidate_rows",
                    lambda conn_arg, account_arg: None,
                )
                legacy_rows = _contracts_involving_account(account_id)
            assert new_rows == legacy_rows, account_id

        _check("user:alice")
        _check("user:bob")
        _check("用户:甲")
        _check("")

        alice_inventory = _contract_inventory(conn, "user:alice")
        assert alice_inventory["parse_errors"] == 3  # c5 (1) + c6 (2)
        assert alice_inventory["total"] == 13
        # c1, c2, c3, c7, c12 creator/list matches; c8/c9/c10 dict-key matches;
        # c11 creator only.  c4 (prefix), c5 (malformed), c6 (non-list/parse
        # error), c13 (other account) do not match.
        assert alice_inventory["involving_account"] == 9
        assert alice_inventory["involving_by_status"] == {"ACTIVE": 8, "SETTLED": 1}
        # _contracts_involving_account keeps its legacy token semantics:
        # dict items are stringified, so c8/c9/c10 are not matched there.
        involving_ids = {row["contract_id"] for row in _contracts_involving_account("user:alice")}
        assert involving_ids == {"c1", "c2", "c3", "c7", "c11", "c12"}
        assert _contracts_involving_account("用户:甲")[0]["contract_id"] == "c13"

        # c7 contains JSON escapes: the raw-text prefilter is declined and the
        # exact full scan is used.  After removing it, the SQL prefilter is
        # active and must agree with the full scan.
        assert _contract_candidate_rows(conn, "user:alice") is None
        with conn:
            conn.execute("DELETE FROM contracts WHERE contract_id = 'c7'")
        assert _contract_candidate_rows(conn, "user:alice") is not None
        _check("user:alice")
        _check("用户:甲")
        alice_inventory = _contract_inventory(conn, "user:alice")
        assert alice_inventory["parse_errors"] == 3
        assert alice_inventory["involving_account"] == 8
        assert alice_inventory["involving_by_status"] == {"ACTIVE": 7, "SETTLED": 1}
        # Non-ASCII ids always use the full-scan fallback; exact legacy result.
        assert _contract_candidate_rows(conn, "用户:甲") is None

        # The full account report agrees between the candidate-sharing SQL path
        # and the legacy full scan.
        new_report = build_account_report("user:alice", now=datetime(2026, 1, 1, tzinfo=timezone.utc))
        with _legacy_explanations(monkeypatch):
            old_report = build_account_report(
                "user:alice", now=datetime(2026, 1, 1, tzinfo=timezone.utc)
            )
        assert new_report == old_report
        assert new_report["obligations"]["contract_inventory"] == alice_inventory


def test_account_rights_targeted_matches_full_scan_with_weird_holder_fields(tmp_path, monkeypatch):
    base = tmp_path / "rooms"
    room = _make_room(base, "rights-parity")
    with bench.isolated_env(base, room, bench.REFERENCE_NOW):
        init_schema()
        conn = get_connection()
        with conn:
            _insert_right_event(conn, "r1", "cred-1", from_holder="User:Alice", to_holder="user:bob", occurred_at=T1)
            _insert_right_event(conn, "r2", "cred-2", from_holder=" user:alice ", occurred_at=T2)
            _insert_right_event(conn, "r3", "cred-3", holder_id="user:alice", occurred_at=T3)
            _insert_right_event(
                conn, "r4", "cred-4", event_type="USED", actor_id="user:alice", holder_id="user:alice", occurred_at=T4
            )
            _insert_right_event(conn, "r5", "cred-5", from_holder="用户:甲", holder_id="用户:甲", occurred_at=T5)
            _insert_right_event(conn, "r6", "cred-6", from_holder="\tuser:alice\n", occurred_at=T6)
            _insert_right_event(conn, "r7", "cred-7", from_holder="user:alice:extra", occurred_at=T7)
            _insert_right_event(conn, "r8", "cred-8", to_holder="user:bob", holder_id="user:bob", occurred_at=T8)

        def views():
            return {
                "all": _account_rights_view("user:alice", from_dt=None, to_dt=None, as_of_dt=None),
                "window": _account_rights_view(
                    "user:alice",
                    from_dt=datetime.fromisoformat(T2),
                    to_dt=datetime.fromisoformat(T4),
                    as_of_dt=None,
                ),
                "as_of": _account_rights_view(
                    "user:alice",
                    from_dt=None,
                    to_dt=None,
                    as_of_dt=datetime.fromisoformat(T3),
                ),
                "non_ascii": _account_rights_view("用户:甲", from_dt=None, to_dt=None, as_of_dt=None),
            }

        targeted = views()
        with monkeypatch.context() as patch:
            patch.setattr(
                accounts_mod,
                "_right_events_for_account",
                lambda account: sources_mod._all_right_events(),
            )
            legacy = views()
        for name in targeted:
            assert targeted[name] == legacy[name], name

        alice_events = targeted["all"]["events"]
        # r1, r2, r3, r4 (actor/holder) and r6 (tab/newline stripped) match;
        # r5 is another account, r7 only a prefix, r8 another account.
        assert {event["right_event_id"] for event in alice_events} == {"r1", "r2", "r3", "r4", "r6"}
        target_ids = {event["right_event_id"] for event in targeted["window"]["events"]}
        assert target_ids == {"r2", "r3", "r4"}
        assert {event["right_event_id"] for event in targeted["as_of"]["events"]} == {"r1", "r2", "r3"}
        assert {event["right_event_id"] for event in targeted["non_ascii"]["events"]} == {"r5"}

        # With non-canonical rows present, the fallback index forces the full
        # scan; after removing them the targeted query equals the exact
        # filtered full table.
        assert _right_events_for_account("user:alice") == _all_right_events()
        assert _right_events_for_account("用户:甲") == _all_right_events()
        with conn:
            conn.execute("DELETE FROM right_events WHERE event_id IN ('r5', 'r6')")
        targeted_rows = _right_events_for_account("user:alice")
        expected_rows = [
            row
            for row in _all_right_events()
            if any(
                _norm(row.get(field)) == "user:alice"
                for field in ("from_holder", "to_holder", "holder_id", "actor_id")
            )
        ]
        assert [row["event_id"] for row in targeted_rows] == [
            row["event_id"] for row in expected_rows
        ]
        # Non-ASCII target keeps the full-scan fallback and the same view.
        assert _right_events_for_account("用户:甲") == _all_right_events()
        assert _account_rights_view("用户:甲", from_dt=None, to_dt=None, as_of_dt=None)["events"] == []


# ---------------------------------------------------------------------------
# 4b. old room migration over corrupt rows: index creation + scan fallback
# ---------------------------------------------------------------------------


def test_init_schema_adds_indexes_over_corrupt_rows_and_results_match_legacy(tmp_path, monkeypatch):
    """An old room containing malformed rows gets the indexes safely.

    Creating the expression/partial indexes must not fail on invalid JSON or
    weird holder fields, must not change any row, and the read paths must agree
    with the legacy full scans both before and after the indexes exist.
    """

    base = tmp_path / "rooms"
    room = _make_room(base, "corrupt-migrate")
    with bench.isolated_env(base, room, bench.REFERENCE_NOW):
        init_schema()
        for account, cash in (("user:alice", 10000.0), ("user:bob", 0.0)):
            create_account(account, owner_type="user", initial_cash=cash)
        conn = get_connection()
        with conn:
            _insert_event(conn, "e-malformed", "EventType.CONTRACT_RULE_EXECUTED", T1, "not-json{")
            _insert_event(conn, "e-list", "EventType.CONTRACT_RULE_EXECUTED", T1, "[1, 2]")
            _insert_event(
                conn,
                "e-bool",
                "EventType.CONTRACT_RULE_EXECUTED",
                T1,
                {"settlement_event_id": True, "rule_id": "r1", "executed": True},
            )
            _insert_event(
                conn,
                "e-num",
                "EventType.CONTRACT_RULE_EXECUTED",
                T1,
                {"settlement_event_id": 4242, "rule_id": "r1", "executed": True},
            )
            _insert_event(
                conn,
                "e-obj",
                "EventType.CONTRACT_RULE_EXECUTED",
                T1,
                {"settlement_event_id": {"a": 1}, "rule_id": "r1", "executed": True},
            )
            for index, lookup_id in enumerate(
                ["sid-malformed", "sid-list", "True", "4242", str({"a": 1})]
            ):
                _insert_ledger(conn, f"la-{index}", "user:alice", lookup_id, -1.0)
                _insert_ledger(conn, f"lb-{index}", "user:bob", lookup_id, 1.0)
            _insert_contract(conn, "c-bad", creator="user:alice", parties="not-json[")
            _insert_contract(conn, "c-esc", creator=None, parties='["user:\\u0061lice"]')
            _insert_contract(conn, "c-cn", creator="用户:甲", parties='["用户:甲"]')
            _insert_right_event(conn, "r-tab", "cred-1", from_holder="\tuser:alice\n", occurred_at=T1)
            _insert_right_event(conn, "r-cn", "cred-2", holder_id="用户:甲", occurred_at=T2)

        new_indexes = (
            "idx_events_settlement_event_id",
            "idx_right_events_from_holder_norm",
            "idx_right_events_to_holder_norm",
            "idx_right_events_holder_id_norm",
            "idx_right_events_actor_id_norm",
            "idx_right_events_non_ascii",
            "idx_contracts_party_json_errors",
            "idx_contracts_party_json_escaped",
        )
        for index_name in new_indexes:
            conn.execute(f"DROP INDEX IF EXISTS {index_name}")
        conn.commit()

        def _present() -> set[str]:
            return {
                str(row["name"])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index'"
                )
            }

        assert not (set(new_indexes) & _present())
        before = bench.fingerprint_room(base, room, deep=True)
        init_schema()  # must create the indexes over corrupt rows without failing
        after = bench.fingerprint_room(base, room, deep=True)
        assert set(new_indexes) <= _present()
        assert after == before, "index migration must not change rows or balances"

        # Still on the corrupt room: settlement / period / report parity.
        for lookup_id in ("sid-malformed", "sid-list", "True", "4242", str({"a": 1})):
            new = explain_settlement_event(lookup_id, observer="user:alice")
            with _legacy_explanations(monkeypatch):
                old = explain_settlement_event(lookup_id, observer="user:alice")
            assert new == old, lookup_id
        for as_of in (None, EARLY):
            new = explain_account_period("user:alice", observer="user:alice", as_of=as_of)
            with _legacy_explanations(monkeypatch):
                old = explain_account_period("user:alice", observer="user:alice", as_of=as_of)
            assert new == old, as_of

        inventory = _contract_inventory(conn, "user:alice")
        assert inventory == _contract_inventory_full_scan(conn, "user:alice")
        assert inventory["parse_errors"] == 1  # c-bad.parties_json
        with monkeypatch.context() as patch:
            patch.setattr(
                account_report_mod,
                "_contract_candidate_rows",
                lambda conn_arg, account_arg: None,
            )
            legacy_rows = _contracts_involving_account("user:alice")
        assert _contracts_involving_account("user:alice") == legacy_rows
        assert {row["contract_id"] for row in legacy_rows} == {"c-bad", "c-esc"}
        rights_events = _account_rights_view(
            "user:alice", from_dt=None, to_dt=None, as_of_dt=None
        )["events"]
        assert {event["right_event_id"] for event in rights_events} == {"r-tab"}


# ---------------------------------------------------------------------------
# 5. cross-contract condition reads use targeted contract events
# ---------------------------------------------------------------------------


def test_cross_contract_condition_reads_targeted_match_full_scan(tmp_path, monkeypatch):
    base = tmp_path / "rooms"
    room = _make_room(base, "condition-parity")
    with bench.isolated_env(base, room, bench.REFERENCE_NOW):
        init_schema()
        conn = get_connection()
        with conn:
            # Contract A: created with alice as required signer, then signed by
            # alice -> reconstructed status before B's target is SIGNED.
            _insert_event(
                conn,
                "a-created",
                "EventType.CONTRACT_CREATED",
                T1,
                {"required_signers": ["user:alice"], "parties": ["user:alice", "user:bob"]},
                contract_id="contract-a",
            )
            _insert_event(
                conn,
                "a-signed",
                "EventType.CONTRACT_SIGNED",
                T2,
                {"signer": "user:alice"},
                contract_id="contract-a",
            )
            # Contract B: two executed runs of rule r1; target is the second.
            _insert_event(
                conn,
                "b-run-1",
                "EventType.CONTRACT_RULE_EXECUTED",
                T3,
                {"rule_id": "r1", "executed": True, "settlement_event_id": "s1"},
                contract_id="contract-b",
            )
            _insert_event(
                conn,
                "b-run-2",
                "EventType.CONTRACT_RULE_EXECUTED",
                T4,
                {"rule_id": "r1", "executed": True, "settlement_event_id": "s2"},
                contract_id="contract-b",
            )

        b_events = _load_contract_events("contract-b")
        target = next(event for event in b_events if event["event_id"] == "b-run-2")
        refs = [
            "contract.status:contract-a",
            "contract.runs:contract-b:r1",
            "contract.status:missing-contract",
        ]
        with monkeypatch.context() as patch:
            calls = {"full": 0}

            def full_loader():
                calls["full"] += 1
                return _load_all_events()

            patch.setattr(sources_mod, "_load_all_events", full_loader)
            legacy = _resolve_condition_reads(
                refs,
                contract_id="contract-b",
                target_event=target,
                all_events_loader=full_loader,
            )
        assert calls["full"] == 1

        def forbidden_loader():
            raise AssertionError("legacy all-events loader must not be used")

        targeted = _resolve_condition_reads(
            refs,
            contract_id="contract-b",
            target_event=target,
            all_events_loader=forbidden_loader,
            contract_events_loader=_load_contract_events,
        )
        assert targeted == legacy
        known, readings, unresolved, notes = targeted
        status_read = next(item for item in readings if item["ref"] == "contract.status:contract-a")
        assert status_read["value"] == "SIGNED"
        runs_read = next(item for item in readings if item["ref"] == "contract.runs:contract-b:r1")
        assert runs_read["value"] == 1.0
        missing_read = next(item for item in readings if item["ref"] == "contract.status:missing-contract")
        assert missing_read["value"] is None
        assert any(item["code"] == "condition_read_unknown" for item in unresolved)
