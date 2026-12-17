"""Bluegold start/resolve/next-day interruption recovery, idempotency and concurrency.

Covers 设计/15 §2 D ("资金只付一次，新闻仍可发两次") and §3 recovery notes:

* ``start`` persists ``phase="starting"`` with its inputs/seed/times/started_at
  before any account/right/news/contract side effect; a same-input retry resumes
  from that intent (never moving started_at/deadline or duplicating messages,
  right, contracts or accounts); a different input is still rejected.
* ``resolve_external`` persists ``phase="resolving"`` with the first effective
  resolve time and the NPC/external fact plan before receipts, notice, right
  cancellation, contracts or quote result; a retry (even after the clock moved)
  replays that plan and fills in only the missing steps.
* Every start/resolve/next-day card, variant, broadcast and per-recipient
  delivery goes through the stable ``bluegold_delivery`` helper.  Interruptions
  at each step are retried with a brand-new ``BlueGoldScenarioService`` and
  compared against an uninterrupted baseline run: cards, variants, deliveries,
  broadcasts, events, contracts, right events, accounts, ledger rows, balances,
  public feed, inboxes and state must all match (UUIDs normalized; counts and
  quotas compared explicitly, never ignored).
* Duplicate/repeated start/resolve/next-day calls and concurrent requests do not
  double-emit messages, double-create contracts or double-charge accounts.
* 261b086-shaped saved state without ``steps``/``started_at`` still resolves and
  settles the next day.

No model or network call is made; only the room's real SQLite tables are used.
"""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest

from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var
from ifrontier.services import rights as rights_service
from ifrontier.services.bluegold import (
    ACTORS,
    DEFAULT_CUSTOMER_OFFER,
    BlueGoldScenarioService,
    SCENARIO_SEED,
    credits,
)
from test_bluegold_playthrough import (
    ALL_ROLES,
    D1,
    D2_12,
    D2_15,
    D3_12,
    DEADLINE,
    PROJECT_ACCOUNTS,
    SLOT_ID,
    _b1_expected_final,
    _claim_all,
    _complete_b1_closing,
    _find_contract,
    _normalize_ids,
    _play_b1,
    _play_b3,
    _play_c,
    _run,
    _sign_activate,
    _sign_activate_run,
    env,
)


# ---------------------------------------------------------------------------
# Snapshot helpers (business keys + explicit counts, UUIDs normalized)
# ---------------------------------------------------------------------------


def _event_kind(raw: Any) -> str:
    text = str(raw or "").strip()
    if text.startswith("EventType."):
        text = text[len("EventType.") :]
    return text.lower().replace(".", "_")


def _rows(conn, sql: str, params: Tuple[Any, ...] = ()) -> List[Dict[str, Any]]:
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def _snapshot(env, room: str) -> Dict[str, Any]:
    """Capture every durable business fact for one room.

    Random UUIDs are normalized.  Real wall-clock columns (news.created_at,
    news_deliveries.delivered_at, ledger_entries.created_at) are deliberately
    excluded because a retry executes at a later real time; game-time columns and
    every order/count are kept.
    """
    with env.use_room(room):
        conn = get_connection()

        news_rows = _rows(
            conn,
            "SELECT card_id, variant_id, kind, text, author_id, publisher_id, "
            "tags_json, truth_payload_json, symbols_json, published_at, "
            "mutation_depth, influence_cost, is_suppressed FROM news ORDER BY rowid",
        )
        card_keys: Dict[str, Optional[str]] = {}
        for row in news_rows:
            if row["variant_id"] is None:
                try:
                    payload = json.loads(row["truth_payload_json"] or "{}")
                except Exception:
                    payload = {}
                card_keys[str(row["card_id"])] = payload.get("card_key")
        cards: List[Dict[str, Any]] = []
        variants: List[Dict[str, Any]] = []
        variants_by_id: Dict[str, Dict[str, Any]] = {}
        for row in news_rows:
            if row["variant_id"] is None:
                try:
                    payload = json.loads(row["truth_payload_json"] or "{}")
                except Exception:
                    payload = {}
                cards.append(
                    _normalize_ids(
                        {
                            "key": payload.get("card_key"),
                            "kind": row["kind"],
                            "publisher_id": row["publisher_id"],
                            "tags": json.loads(row["tags_json"] or "[]"),
                            "truth_payload": payload,
                            "symbols": json.loads(row["symbols_json"] or "[]"),
                            "published_at": row["published_at"],
                            "suppressed": bool(row["is_suppressed"]),
                        }
                    )
                )
            else:
                variants_by_id[str(row["variant_id"])] = row
                variants.append(
                    _normalize_ids(
                        {
                            "card_key": card_keys.get(str(row["card_id"])),
                            "text": row["text"],
                            "author_id": row["author_id"],
                            "published_at": row["published_at"],
                            "depth": row["mutation_depth"],
                            "influence_cost": row["influence_cost"],
                            "suppressed": bool(row["is_suppressed"]),
                        }
                    )
                )

        deliveries: List[Dict[str, Any]] = []
        for row in _rows(
            conn,
            "SELECT delivery_id, card_id, variant_id, to_player_id, from_actor_id, "
            "visibility_level, delivery_reason FROM news_deliveries ORDER BY rowid",
        ):
            variant_row = variants_by_id.get(str(row["variant_id"]), {})
            deliveries.append(
                _normalize_ids(
                    {
                        "card_key": card_keys.get(str(row["card_id"])),
                        "text": variant_row.get("text"),
                        "to_player": row["to_player_id"],
                        "from_actor": row["from_actor_id"],
                        "visibility": row["visibility_level"],
                        "reason": row["delivery_reason"],
                    }
                )
            )
        deliveries_by_reason: Dict[str, int] = {}
        for item in deliveries:
            key = str(item["reason"])
            deliveries_by_reason[key] = deliveries_by_reason.get(key, 0) + 1

        events: List[Dict[str, Any]] = []
        broadcasts: List[Dict[str, Any]] = []
        events_by_kind: Dict[str, int] = {}
        for row in _rows(
            conn,
            "SELECT event_id, event_type, occurred_at, correlation_id, actor_user_id, "
            "contract_id, payload_json FROM events ORDER BY rowid",
        ):
            kind = _event_kind(row["event_type"])
            events_by_kind[kind] = events_by_kind.get(kind, 0) + 1
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except Exception:
                payload = {}
            entry: Dict[str, Any] = {
                "kind": kind,
                "occurred_at": row["occurred_at"],
                "actor_user_id": row["actor_user_id"],
                "contract_id": _normalize_ids(row["contract_id"]),
                "payload": _normalize_ids(payload),
            }
            if kind.startswith("news_"):
                # Stable business correlation id must be identical across runs.
                entry["correlation_id"] = str(row["correlation_id"] or "")
            events.append(entry)
            if kind == "news_broadcasted":
                broadcasts.append(
                    _normalize_ids(
                        {
                            "occurred_at": row["occurred_at"],
                            "channel": payload.get("channel"),
                            "delivered_count": payload.get("delivered_count"),
                            "variant_id": payload.get("variant_id"),
                        }
                    )
                )

        contracts: List[Dict[str, Any]] = []
        for row in _rows(
            conn,
            "SELECT contract_id, kind, title, status, terms_json, parties_json, "
            "required_signers_json, signed_parties_json, trigger_policy_json, "
            "has_rules, creator_id, rule_state_json, created_at, updated_at, "
            "signed_at, activated_at FROM contracts ORDER BY rowid",
        ):
            contracts.append(
                _normalize_ids(
                    {
                        "title": row["title"],
                        "kind": row["kind"],
                        "status": row["status"],
                        "terms": json.loads(row["terms_json"] or "{}"),
                        "parties": json.loads(row["parties_json"] or "[]"),
                        "required": json.loads(row["required_signers_json"] or "[]"),
                        "signed": json.loads(row["signed_parties_json"] or "[]"),
                        "trigger_policy": json.loads(row["trigger_policy_json"] or "{}"),
                        "has_rules": bool(row["has_rules"]),
                        "creator_id": row["creator_id"],
                        "rule_state": json.loads(row["rule_state_json"] or "{}"),
                        "created_at": row["created_at"],
                        "updated_at": row["updated_at"],
                        "signed_at": row["signed_at"],
                        "activated_at": row["activated_at"],
                    }
                )
            )

        rights_rows = _rows(
            conn,
            "SELECT credential_id, kind, issuer_id, holder_id, subject_id, expires_at, "
            "version, status, locked_by, lock_expires_at, used_at, used_by, "
            "metadata_json FROM rights ORDER BY rowid",
        )
        right_events: List[Dict[str, Any]] = []
        for event in rights_service.list_right_events(SLOT_ID):
            right_events.append(
                _normalize_ids(
                    {
                        "event_type": event.get("event_type"),
                        "version": event.get("version"),
                        "from_holder": event.get("from_holder"),
                        "to_holder": event.get("to_holder"),
                        "holder_id": event.get("holder_id"),
                        "actor_id": event.get("actor_id"),
                        "occurred_at": event.get("occurred_at"),
                    }
                )
            )

        accounts: List[Dict[str, Any]] = []
        for row in _rows(
            conn,
            "SELECT account_id, owner_type, cash, status, total_valuation "
            "FROM accounts ORDER BY rowid",
        ):
            accounts.append(
                {
                    "account_id": row["account_id"],
                    "owner_type": row["owner_type"],
                    "cash": round(float(row["cash"]), 4),
                    "status": row["status"],
                    "total_valuation": round(float(row["total_valuation"] or 0.0), 4),
                }
            )
        ledger: List[Dict[str, Any]] = []
        for row in _rows(
            conn,
            "SELECT account_id, asset_type, symbol, delta FROM ledger_entries ORDER BY rowid",
        ):
            ledger.append(
                {
                    "account_id": row["account_id"],
                    "asset_type": row["asset_type"],
                    "symbol": row["symbol"],
                    "delta": round(float(row["delta"]), 4),
                }
            )
        news_users = [row["user_id"] for row in _rows(conn, "SELECT user_id FROM news_users ORDER BY rowid")]

        state = BlueGoldScenarioService()._load_state()
        state_norm = _normalize_ids(state) if state is not None else None

    feed_items = [
        _normalize_ids(
            {
                "created_at": item.get("created_at"),
                "kind": item.get("kind"),
                "author_id": item.get("author_id"),
                "text": item.get("text"),
                "tags": item.get("tags"),
                "symbols": item.get("symbols"),
            }
        )
        for item in env.public_feed(room)
    ]

    inboxes: Dict[str, Dict[str, Any]] = {}
    for role in ALL_ROLES:
        items = env.inbox(f"user:{role}", room)
        normalized = [
            _normalize_ids(
                {
                    "text": item.get("text"),
                    "reason": item.get("delivery_reason"),
                    "from_actor": item.get("from_actor_id"),
                    "visibility": item.get("visibility_level"),
                    "kind": item.get("kind"),
                }
            )
            for item in items
        ]
        inboxes[role] = {
            "count": len(normalized),
            "items": sorted(
                normalized,
                key=lambda item: json.dumps(item, ensure_ascii=False, sort_keys=True),
            ),
        }

    chronicle = _normalize_ids(env.chronicle(room)["entries"])

    counts = {
        "accounts": len(accounts),
        "news_users": len(news_users),
        "cards": len(cards),
        "variants": len(variants),
        "deliveries": len(deliveries),
        "deliveries_by_reason": deliveries_by_reason,
        "broadcasts": len(broadcasts),
        "events": len(events),
        "events_by_kind": events_by_kind,
        "contracts": len(contracts),
        "right_events": len(right_events),
        "ledger_entries": len(ledger),
        "public_feed": len(feed_items),
        "chronicle": len(chronicle),
        "inbox": {role: inboxes[role]["count"] for role in ALL_ROLES},
    }
    return {
        "counts": counts,
        "cards": cards,
        "variants": variants,
        "deliveries": deliveries,
        "broadcasts": broadcasts,
        "events": events,
        "contracts": contracts,
        "rights": _normalize_ids(rights_rows),
        "right_events": right_events,
        "accounts": accounts,
        "ledger": ledger,
        "news_users": news_users,
        "feed": feed_items,
        "inboxes": inboxes,
        "chronicle": chronicle,
        "state": state_norm,
    }


def _assert_matches_baseline(actual: Dict[str, Any], baseline: Dict[str, Any], label: str = "") -> None:
    assert actual["counts"] == baseline["counts"], f"{label}: counts differ"
    for key in (
        "cards",
        "variants",
        "deliveries",
        "broadcasts",
        "events",
        "contracts",
        "rights",
        "right_events",
        "accounts",
        "ledger",
        "news_users",
        "feed",
        "inboxes",
        "chronicle",
        "state",
    ):
        assert actual[key] == baseline[key], f"{label}: {key} differs"


# ---------------------------------------------------------------------------
# Baseline caching + fault injection
# ---------------------------------------------------------------------------

_BASELINE_CACHE: Dict[str, Dict[str, Any]] = {}


def _baseline(env, mode: str) -> Dict[str, Any]:
    """Run one uninterrupted baseline per branch; env-independent business facts."""
    if mode in _BASELINE_CACHE:
        return _BASELINE_CACHE[mode]
    room = env.new_room()
    env.set_time(D1)
    if mode == "B1":
        _play_b1(env, room)
    elif mode == "B3":
        _play_b3(env, room)
    elif mode == "C":
        _play_c(env, room)
    else:  # pragma: no cover - test plumbing
        raise AssertionError(f"unknown mode {mode!r}")
    _claim_all(env, room)
    snap = _snapshot(env, room)
    _BASELINE_CACHE[mode] = snap
    return snap


@contextmanager
def _fault(monkeypatch, injector: Callable[[Any, Any], None], service):
    with monkeypatch.context() as m:
        injector(m, service)
        yield


def _after_rights_call(attr: str):
    def apply(m, service):
        original = getattr(rights_service, attr)

        def wrapper(*args, **kwargs):
            result = original(*args, **kwargs)
            raise RuntimeError(f"injected after rights.{attr}")

        m.setattr(rights_service, attr, wrapper)

    return apply


def _after_news_call(attr: str):
    def apply(m, service):
        original = getattr(service._news, attr)

        def wrapper(*args, **kwargs):
            result = original(*args, **kwargs)
            raise RuntimeError(f"injected after news.{attr}")

        m.setattr(service._news, attr, wrapper)

    return apply


def _after_method_call(name: str, nth: int = 1):
    def apply(m, service):
        original = getattr(service, name)
        calls = {"n": 0}

        def wrapper(*args, **kwargs):
            result = original(*args, **kwargs)
            calls["n"] += 1
            if calls["n"] == nth:
                raise RuntimeError(f"injected after {name} #{nth}")
            return result

        m.setattr(service, name, wrapper)

    return apply


def _raise_before_method(name: str):
    def apply(m, service):
        def boom(*args, **kwargs):
            raise RuntimeError(f"injected before {name}")

        m.setattr(service, name, boom)

    return apply


def _raise_on_phase_save(phase: str):
    def apply(m, service):
        original = service._save_state

        def wrapper(state):
            if isinstance(state, dict) and state.get("phase") == phase:
                raise RuntimeError(f"injected before saving phase={phase}")
            return original(state)

        m.setattr(service, "_save_state", wrapper)

    return apply


def _after_delivery(reason: str, nth: int):
    def apply(m, service):
        original = service._news.deliver_variant
        calls = {"n": 0}

        def wrapper(*args, **kwargs):
            result = original(*args, **kwargs)
            if str(kwargs.get("delivery_reason") or "").upper() == reason.upper():
                calls["n"] += 1
                if calls["n"] == nth:
                    raise RuntimeError(f"injected after delivery {nth} of {reason}")
            return result

        m.setattr(service._news, "deliver_variant", wrapper)

    return apply


START_FAULTS = {
    "right_issued": _after_rights_call("issue_credential"),
    "card_created": _after_news_call("create_card"),
    "variant_emitted": _after_news_call("emit_variant"),
    "broadcasted": _after_news_call("broadcast_variant"),
    "mid_private_delivery": _after_delivery("SCENARIO_BRIEF", 2),
    "info_contract_created": _after_method_call("_create_contract", 1),
    "final_save": _raise_on_phase_save("started"),
}

RESOLVE_FAULTS = {
    "receipt_card_created": _after_news_call("create_card"),
    "receipt_variant_emitted": _after_news_call("emit_variant"),
    "receipt_delivery_partial": _after_delivery("EXTERNAL_RECEIPT", 2),
    "notice_broadcasted": _after_news_call("broadcast_variant"),
    "after_npc_decision": _raise_before_method("_execute_resolve"),
    "contract_created": _after_method_call("_create_contract", 2),
    "final_save": _raise_on_phase_save("resolved"),
}

NEXT_DAY_FAULTS = {
    "result_broadcasted": _after_news_call("broadcast_variant"),
    "review_delivery_partial": _after_delivery("PERSONAL_REVIEW", 2),
}

VARIANT_START_KWARGS = {
    "B1": {"external_outcome": "B", "customer_offer": DEFAULT_CUSTOMER_OFFER},
    "B3": {"external_outcome": "B", "customer_offer": credits(3.5)},
    "C": {"external_outcome": "C", "customer_offer": DEFAULT_CUSTOMER_OFFER},
}


def _play_interrupted(
    env,
    monkeypatch,
    room: str,
    *,
    mode: str,
    fault_phase: str,
    injector,
    retry_time: Optional[str] = None,
) -> Dict[str, Any]:
    """Play one branch, injecting a failure during ``fault_phase`` and retrying."""
    start_kwargs = VARIANT_START_KWARGS[mode]
    env.set_time(D1)
    if fault_phase == "start":
        with env.use_room(room):
            service = BlueGoldScenarioService()
            with _fault(monkeypatch, injector, service):
                with pytest.raises(RuntimeError, match="injected"):
                    service.start(**start_kwargs)
        if retry_time:
            env.set_time(retry_time)
        start_state = env.start(room, **start_kwargs)
    else:
        start_state = env.start(room, **start_kwargs)

    _claim_all(env, room)
    _sign_activate_run(env, room, start_state["contracts"]["info"])

    env.set_time(D2_12)
    if fault_phase == "resolve":
        with env.use_room(room):
            service = BlueGoldScenarioService()
            with _fault(monkeypatch, injector, service):
                with pytest.raises(RuntimeError, match="injected"):
                    service.resolve_external()
        if retry_time:
            env.set_time(retry_time)
        resolved_state = env.resolve(room)
    else:
        resolved_state = env.resolve(room)

    if mode == "B1":
        env.set_time(D2_15)
        _sign_activate(env, room, resolved_state["contracts"]["repayment"])
        _sign_activate(env, room, resolved_state["contracts"]["closing"])
        _run(env, room, resolved_state["contracts"]["closing"])

    env.set_time(D3_12)
    if fault_phase == "next_day":
        with env.use_room(room):
            service = BlueGoldScenarioService()
            with _fault(monkeypatch, injector, service):
                with pytest.raises(RuntimeError, match="injected"):
                    service.next_day()
        final_state = env.next_day(room)
    else:
        final_state = env.next_day(room)
    return {"start": start_state, "resolved": resolved_state, "final": final_state}


# ---------------------------------------------------------------------------
# Baseline sanity
# ---------------------------------------------------------------------------


def test_baseline_snapshot_is_room_independent(env):
    first = _baseline(env, "B1")
    room = env.new_room()
    env.set_time(D1)
    _play_b1(env, room)
    _claim_all(env, room)
    second = _snapshot(env, room)

    _assert_matches_baseline(second, first, "baseline replay")
    counts = second["counts"]
    # Cards: tender, brief, warning, receipts, notice, quote_result, result, review.
    assert counts["cards"] == 8
    assert counts["variants"] == 16
    # 3 public broadcasts x 5 users + 4 briefs + 1 warning + 3 receipts + 1 quote + 4 reviews.
    assert counts["deliveries"] == 28
    assert counts["deliveries_by_reason"]["BROADCAST"] == 15
    assert counts["broadcasts"] == 3
    assert counts["contracts"] == 4  # info, next-day inflow, repayment, closing
    assert counts["inbox"] == {
        "bluegold": 8,
        "bank": 6,
        "logistics": 6,
        "broker": 5,
        "observer": 3,
    }


# ---------------------------------------------------------------------------
# start interruption / intent persistence
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("fault_name", list(START_FAULTS))
def test_start_interruption_recovers_to_baseline(env, monkeypatch, fault_name):
    baseline = _baseline(env, "B1")
    room = env.new_room()
    _play_interrupted(
        env,
        monkeypatch,
        room,
        mode="B1",
        fault_phase="start",
        injector=START_FAULTS[fault_name],
    )
    _claim_all(env, room)
    snap = _snapshot(env, room)
    _assert_matches_baseline(snap, baseline, f"start fault {fault_name}")


def test_start_persists_intent_before_side_effects_and_rejects_different_retry(env, monkeypatch):
    baseline = _baseline(env, "B1")
    room = env.room
    env.set_time(D1)
    with env.use_room(room):
        service = BlueGoldScenarioService()
        with _fault(monkeypatch, _raise_before_method("_ensure_accounts"), service):
            with pytest.raises(RuntimeError, match="injected"):
                service.start()

    checkpoint = env.state(room)
    assert checkpoint["phase"] == "starting"
    assert checkpoint["seed"] == SCENARIO_SEED
    assert checkpoint["inputs"] == {
        "external_outcome": "B",
        "customer_offer": DEFAULT_CUSTOMER_OFFER,
        "fee_payer": "BANK",
    }
    assert checkpoint["started_at"] == D1
    assert checkpoint["times"]["started_at"] == D1
    assert checkpoint["times"]["deadline"] == DEADLINE
    assert checkpoint["right"]["credential_id"] == SLOT_ID
    assert checkpoint["right"]["issued_event_id"] is None

    # The intent was saved before any account/right/news/contract side effect.
    with env.use_room(room):
        conn = get_connection()
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM news").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM contracts").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM rights").fetchone()[0] == 0
        account_ids = {row[0] for row in conn.execute("SELECT account_id FROM accounts")}
        # No scenario project/actor account exists yet (the schema seeds other
        # system accounts, and the fixture creates only the observer account).
        assert not (set(PROJECT_ACCOUNTS.values()) & account_ids)
        assert not (set(ACTORS.values()) & account_ids)
        assert "user:observer" in account_ids
        # resolve/next_day cannot run before start finished; the early phase is
        # only visible while the start intent is waiting for its retry.
        with pytest.raises(ValueError, match="start is incomplete"):
            BlueGoldScenarioService().resolve_external()
        with pytest.raises(ValueError, match="resolve the external state"):
            BlueGoldScenarioService().next_day()
        # A different retry input is still rejected and does not consume intent.
        with pytest.raises(ValueError, match="different inputs"):
            BlueGoldScenarioService().start(customer_offer=credits(5))
        assert BlueGoldScenarioService()._load_state()["phase"] == "starting"

    later = "2026-12-16T12:00:00+00:00"
    env.set_time(later)
    start_state = env.start(room)
    assert start_state["phase"] == "started"
    # started_at/deadline/phase are the persisted first-step values, not "later".
    assert start_state["started_at"] == D1
    assert start_state["times"]["started_at"] == D1
    assert start_state["times"]["deadline"] == DEADLINE
    with env.use_room(room):
        news_rows = get_connection().execute(
            "SELECT published_at FROM news WHERE variant_id IS NULL ORDER BY rowid"
        ).fetchall()
        assert {str(row[0]) for row in news_rows} == {D1}
        event_times = {
            str(row[0])
            for row in get_connection().execute(
                "SELECT occurred_at FROM events WHERE event_type LIKE '%NEWS%'"
                " OR event_type LIKE '%news%'"
            ).fetchall()
        }
        assert event_times == {D1}

    _claim_all(env, room)
    snap = _snapshot(env, room)
    assert snap["counts"]["cards"] == 3
    assert snap["counts"]["variants"] == 6
    assert snap["counts"]["deliveries"] == 10
    assert snap["counts"]["contracts"] == 1
    assert snap["counts"]["right_events"] == 1
    # Schema-seeded system accounts are unchanged; the 13 scenario accounts
    # (4 project + 5 external + 4 actors, plus the observer) exist exactly once.
    assert snap["counts"]["accounts"] == baseline["counts"]["accounts"]
    account_ids = {item["account_id"] for item in snap["accounts"]}
    assert set(PROJECT_ACCOUNTS.values()) <= account_ids
    assert set(ACTORS.values()) <= account_ids


def test_start_retry_after_clock_move_keeps_first_time_and_full_baseline(env, monkeypatch):
    baseline = _baseline(env, "B1")
    room = env.new_room()
    env.set_time(D1)
    # Interrupt after the info contract (already created at D1), then retry at noon.
    with env.use_room(room):
        service = BlueGoldScenarioService()
        with _fault(monkeypatch, _after_method_call("_create_contract", 1), service):
            with pytest.raises(RuntimeError, match="injected"):
                service.start()
    assert env.state(room)["phase"] == "starting"

    later = "2026-12-16T12:00:00+00:00"
    env.set_time(later)
    start_state = env.start(room)
    assert start_state["phase"] == "started"
    assert start_state["times"]["started_at"] == D1
    assert start_state["times"]["deadline"] == DEADLINE
    # Player actions below happen at the baseline clock; the 12:00 retry itself
    # must add no event at all (the info contract already existed at D1).
    env.set_time(D1)
    _claim_all(env, room)
    _sign_activate_run(env, room, start_state["contracts"]["info"])
    env.set_time(D2_12)
    resolved = env.resolve(room)
    env.set_time(D2_15)
    _sign_activate(env, room, resolved["contracts"]["repayment"])
    _sign_activate(env, room, resolved["contracts"]["closing"])
    _run(env, room, resolved["contracts"]["closing"])
    env.set_time(D3_12)
    final = env.next_day(room)
    assert final["phase"] == "finalized"
    _claim_all(env, room)
    snap = _snapshot(env, room)
    # The info contract and all start messages already existed at D1; the later
    # retry only saved state, so even game-time event order matches the baseline.
    _assert_matches_baseline(snap, baseline, "start late retry")
    with env.use_room(room):
        event_times = {
            str(row[0]) for row in get_connection().execute("SELECT occurred_at FROM events")
        }
    assert later not in event_times


# ---------------------------------------------------------------------------
# resolve interruption / first effective time
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("fault_name", list(RESOLVE_FAULTS))
def test_resolve_interruption_recovers_to_baseline(env, monkeypatch, fault_name):
    baseline = _baseline(env, "B1")
    room = env.new_room()
    _play_interrupted(
        env,
        monkeypatch,
        room,
        mode="B1",
        fault_phase="resolve",
        injector=RESOLVE_FAULTS[fault_name],
    )
    _claim_all(env, room)
    snap = _snapshot(env, room)
    _assert_matches_baseline(snap, baseline, f"resolve fault {fault_name}")


def test_resolve_cancel_right_interruption_recovers_to_baseline_c(env, monkeypatch):
    baseline = _baseline(env, "C")
    room = env.new_room()
    _play_interrupted(
        env,
        monkeypatch,
        room,
        mode="C",
        fault_phase="resolve",
        injector=_after_rights_call("cancel_credential"),
    )
    _claim_all(env, room)
    snap = _snapshot(env, room)
    _assert_matches_baseline(snap, baseline, "resolve right cancel")
    assert snap["counts"]["right_events"] == 2
    assert [event["event_type"] for event in snap["right_events"]] == ["ISSUED", "CANCELLED"]


def test_ordinary_sale_resolve_interruption_recovers_after_right_moved(env, monkeypatch):
    """B3: retry after the backup right was already sold must not switch branch."""
    baseline = _baseline(env, "B3")
    room = env.new_room()
    _play_interrupted(
        env,
        monkeypatch,
        room,
        mode="B3",
        fault_phase="resolve",
        injector=_after_method_call("_create_and_run_external", 1),
    )
    _claim_all(env, room)
    snap = _snapshot(env, room)
    _assert_matches_baseline(snap, baseline, "B3 ordinary sale retry")
    # Sale executed once: cash and right moved exactly once, no bluegold closing.
    balances = {item["account_id"]: item["cash"] for item in snap["accounts"]}
    assert balances["project:logistics"] == credits(3.5)
    assert balances["external:customer"] == credits(10) - credits(3.5)
    assert [event["event_type"] for event in snap["right_events"]] == ["ISSUED", "TRANSFERRED"]
    assert snap["state"]["external"]["ordinary_sale"]["price"] == credits(3.5)
    assert snap["state"]["decisions"]["resolve"]["logistics"]["decision"] == "REFUSE_AND_SELL_EXTERNAL"
    assert "closing" not in snap["state"]["contracts"]


def test_resolve_retry_after_clock_move_keeps_first_effective_time(env, monkeypatch):
    """C: all resolve facts/decisions/events stay at the first 12:00 resolve time."""
    baseline = _baseline(env, "C")
    room = env.new_room()
    env.set_time(D1)
    start_state = env.start(room, external_outcome="C", customer_offer=DEFAULT_CUSTOMER_OFFER)
    _claim_all(env, room)
    _sign_activate_run(env, room, start_state["contracts"]["info"])
    env.set_time(D2_12)
    with env.use_room(room):
        service = BlueGoldScenarioService()
        with _fault(monkeypatch, _after_rights_call("cancel_credential"), service):
            with pytest.raises(RuntimeError, match="injected"):
                service.resolve_external()

    checkpoint = env.state(room)
    assert checkpoint["phase"] == "resolving"
    assert checkpoint["steps"]["resolve"]["requested_at"] == D2_12
    assert checkpoint["steps"]["resolve"]["effective_at"] == D2_12
    assert checkpoint["steps"]["resolve"]["plan"]["branch"] == "cancelled"
    assert checkpoint["external"]["resolved_at"] == D2_12
    assert checkpoint["decisions"]["resolve"]["logistics"]["decision"] == "REFUSE_NO_AVAILABLE_SLOT"
    # Receipts/notice were emitted and the right was cancelled, but the state
    # checkpoint still precedes the public-notice chronicle entry and quote.
    with env.use_room(room):
        assert [entry["kind"] for entry in checkpoint["chronicle"]] == ["tender"]
        cancel_events = [
            event
            for event in rights_service.list_right_events(SLOT_ID)
            if event.get("event_type") == "CANCELLED"
        ]
        assert len(cancel_events) == 1 and cancel_events[0]["occurred_at"] == D2_12

    env.set_time(D2_15)
    resolved = env.resolve(room)
    assert resolved["phase"] == "resolved"
    assert resolved["external"]["resolved_at"] == D2_12
    assert resolved["steps"]["resolve"]["requested_at"] == D2_12
    assert resolved["steps"]["resolve"]["effective_at"] == D2_12
    env.set_time(D3_12)
    final = env.next_day(room)
    assert final["phase"] == "finalized"

    _claim_all(env, room)
    snap = _snapshot(env, room)
    _assert_matches_baseline(snap, baseline, "C resolve late retry")
    # No resolve event was re-created at the retry clock 15:00.
    with env.use_room(room):
        event_times = {
            str(row[0]) for row in get_connection().execute("SELECT occurred_at FROM events")
        }
    assert D2_15 not in event_times
    assert D2_12 in event_times


def test_resolve_before_due_does_not_persist_intent(env):
    room = env.room
    env.set_time(D1)
    start_state = env.start(room)
    _claim_all(env, room)
    _sign_activate_run(env, room, start_state["contracts"]["info"])
    env.set_time("2026-12-17T11:59:59+00:00")
    with env.use_room(room):
        with pytest.raises(ValueError, match="not due yet"):
            BlueGoldScenarioService().resolve_external()
        state = BlueGoldScenarioService()._load_state()
        assert state["phase"] == "started"
        assert "resolve" not in (state.get("steps") or {})
    env.set_time(D2_12)
    resolved = env.resolve(room)
    assert resolved["phase"] == "resolved"
    assert resolved["external"]["resolved_at"] == D2_12


# ---------------------------------------------------------------------------
# next-day interruption (messages go through the same helper)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("fault_name", list(NEXT_DAY_FAULTS))
def test_next_day_interruption_recovers_to_baseline(env, monkeypatch, fault_name):
    baseline = _baseline(env, "B1")
    room = env.new_room()
    _play_interrupted(
        env,
        monkeypatch,
        room,
        mode="B1",
        fault_phase="next_day",
        injector=NEXT_DAY_FAULTS[fault_name],
    )
    _claim_all(env, room)
    snap = _snapshot(env, room)
    _assert_matches_baseline(snap, baseline, f"next-day fault {fault_name}")


# ---------------------------------------------------------------------------
# repeated calls
# ---------------------------------------------------------------------------


def test_repeated_start_resolve_next_day_calls_are_idempotent(env):
    baseline = _baseline(env, "B1")
    room = env.room
    env.set_time(D1)
    env.start(room)
    _claim_all(env, room)
    info = _find_contract(env.player_contracts("user:bluegold", room), "预警情报交易")
    _sign_activate_run(env, room, info["contract_id"])

    start_before = _snapshot(env, room)
    with env.use_room(room):
        service = BlueGoldScenarioService()
        assert service.start()["phase"] == "started"
        with pytest.raises(ValueError, match="different inputs"):
            service.start(customer_offer=credits(5))
    assert _snapshot(env, room) == start_before

    env.set_time(D2_12)
    resolved = env.resolve(room)
    assert resolved["phase"] == "resolved"
    resolved_before = _snapshot(env, room)
    with env.use_room(room):
        service = BlueGoldScenarioService()
        assert service.resolve_external()["phase"] == "resolved"
        assert service.start()["phase"] == "resolved"
        with pytest.raises(ValueError, match="different inputs"):
            service.start(customer_offer=credits(5))
    assert _snapshot(env, room) == resolved_before

    env.set_time(D2_15)
    _sign_activate(env, room, resolved["contracts"]["repayment"])
    _sign_activate(env, room, resolved["contracts"]["closing"])
    _run(env, room, resolved["contracts"]["closing"])
    env.set_time(D3_12)
    final = env.next_day(room)
    assert final["phase"] == "finalized"
    _claim_all(env, room)
    final_before = _snapshot(env, room)

    with env.use_room(room):
        service = BlueGoldScenarioService()
        assert service.next_day()["phase"] == "finalized"
        assert service.resolve_external()["phase"] == "finalized"
        assert service.start()["phase"] == "finalized"
        with pytest.raises(ValueError, match="different inputs"):
            service.start(customer_offer=credits(5))
    assert _snapshot(env, room) == final_before
    _assert_matches_baseline(final_before, baseline, "repeated calls")


# ---------------------------------------------------------------------------
# concurrency
# ---------------------------------------------------------------------------


def _run_threads(room: str, method: str, *, count: int = 2, kwargs: Optional[Dict[str, Any]] = None):
    barrier = threading.Barrier(count)
    results: List[Tuple[str, Any]] = []
    guard = threading.Lock()

    def worker():
        token = room_id_var.set(room)
        try:
            barrier.wait(timeout=15)
            service = BlueGoldScenarioService()
            try:
                value = getattr(service, method)(**(kwargs or {}))
                with guard:
                    results.append(("ok", value))
            except Exception as exc:  # pragma: no cover - assertion shows the failure
                with guard:
                    results.append(("err", repr(exc)))
        finally:
            close_connection(room)
            room_id_var.reset(token)

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads), "worker thread did not finish"
    return results


def test_concurrent_start_requests_emit_once(env):
    ref_room = env.new_room()
    env.set_time(D1)
    env.start(ref_room)
    _claim_all(env, ref_room)
    reference = _snapshot(env, ref_room)

    room = env.new_room()
    env.set_time(D1)
    results = _run_threads(room, "start", count=3)
    assert [status for status, _ in results] == ["ok", "ok", "ok"], results
    assert all(payload["phase"] == "started" for _, payload in results)
    # Every caller sees the same first-step intent (same started_at/times).
    assert {payload["times"]["started_at"] for _, payload in results} == {D1}
    _claim_all(env, room)
    snap = _snapshot(env, room)
    _assert_matches_baseline(snap, reference, "concurrent start")


def test_concurrent_resolve_requests_do_not_double_sell_or_emit(env):
    baseline = _baseline(env, "B3")
    room = env.new_room()
    env.set_time(D1)
    start_state = env.start(room, external_outcome="B", customer_offer=credits(3.5))
    _claim_all(env, room)
    _sign_activate_run(env, room, start_state["contracts"]["info"])
    env.set_time(D2_12)
    results = _run_threads(room, "resolve_external", count=3)
    assert [status for status, _ in results] == ["ok", "ok", "ok"], results
    assert all(payload["phase"] == "resolved" for _, payload in results)
    assert env.resolve(room)["phase"] == "resolved"  # repeated call is a no-op
    env.set_time(D3_12)
    final = env.next_day(room)
    assert final["phase"] == "finalized"
    _claim_all(env, room)
    snap = _snapshot(env, room)
    _assert_matches_baseline(snap, baseline, "concurrent resolve")
    balances = {item["account_id"]: item["cash"] for item in snap["accounts"]}
    assert balances["project:logistics"] == credits(3.5)
    assert balances["external:customer"] == credits(10) - credits(3.5)


def test_concurrent_next_day_requests_settle_once(env):
    baseline = _baseline(env, "B1")
    room = env.new_room()
    _complete_b1_closing(env, room)
    env.set_time(D3_12)
    results = _run_threads(room, "next_day", count=3)
    assert [status for status, _ in results] == ["ok", "ok", "ok"], results
    assert all(payload["phase"] == "finalized" for _, payload in results)
    _claim_all(env, room)
    snap = _snapshot(env, room)
    _assert_matches_baseline(snap, baseline, "concurrent next-day")
    balances = {item["account_id"]: item["cash"] for item in snap["accounts"]}
    expected = _b1_expected_final()
    for account_id, amount in expected.items():
        assert balances[account_id] == pytest.approx(amount, abs=0.005)


# ---------------------------------------------------------------------------
# 261b086-shaped saved state (no steps/new fields)
# ---------------------------------------------------------------------------


def _strip_new_state_fields(env, room: str) -> Dict[str, Any]:
    with env.use_room(room):
        service = BlueGoldScenarioService()
        state = service._load_state()
        assert state is not None
        state.pop("steps", None)
        state.pop("started_at", None)
        news_map = state.get("news")
        if isinstance(news_map, dict):
            # Old start stored only warning_variant (no warning_variants map).
            news_map.pop("warning_variants", None)
        service._save_state(state)
        return state


def test_legacy_started_state_without_steps_resolves_and_settles(env):
    room = env.room
    env.set_time(D1)
    start_state = env.start(room)
    _strip_new_state_fields(env, room)
    assert "steps" not in env.state(room) and "started_at" not in env.state(room)
    assert env.state(room)["phase"] == "started"

    _claim_all(env, room)
    info = _find_contract(env.player_contracts("user:bluegold", room), "预警情报交易")
    _sign_activate_run(env, room, info["contract_id"])
    env.set_time(D2_12)
    resolved = env.resolve(room)
    assert resolved["phase"] == "resolved"
    env.set_time(D2_15)
    contracts = env.player_contracts("user:bluegold", room)
    repayment = _find_contract(contracts, "次日偿还")
    closing = _find_contract(contracts, "一揽子交割")
    _sign_activate(env, room, repayment["contract_id"])
    _sign_activate(env, room, closing["contract_id"])
    _run(env, room, closing["contract_id"])
    env.set_time(D3_12)
    final = env.next_day(room)
    assert final["phase"] == "finalized"
    assert final["outcome"]["project_succeeded"] is True
    _claim_all(env, room)
    balances = {item["account_id"]: item["cash"] for item in _snapshot(env, room)["accounts"]}
    for account_id, amount in _b1_expected_final().items():
        assert balances[account_id] == pytest.approx(amount, abs=0.005)


def test_legacy_resolved_state_without_steps_settles_next_day(env):
    room = env.room
    _complete_b1_closing(env, room)
    _strip_new_state_fields(env, room)
    legacy = env.state(room)
    assert legacy["phase"] == "resolved"
    assert "steps" not in legacy and "started_at" not in legacy
    env.set_time(D3_12)
    final = env.next_day(room)
    assert final["phase"] == "finalized"
    assert final["outcome"]["project_succeeded"] is True
    _claim_all(env, room)
    balances = {item["account_id"]: item["cash"] for item in _snapshot(env, room)["accounts"]}
    for account_id, amount in _b1_expected_final().items():
        assert balances[account_id] == pytest.approx(amount, abs=0.005)


# ---------------------------------------------------------------------------
# delivery identity: stable correlation ids + no duplicate broadcast on retry
# ---------------------------------------------------------------------------


def test_delivery_correlation_ids_are_stable_across_rooms(env):
    """Each fixed message step keeps the same business correlation id per seed."""
    from ifrontier.services.bluegold_delivery import (
        broadcast_correlation_id,
        card_correlation_id,
        delivery_correlation_id,
        variant_correlation_id,
    )

    baseline = _baseline(env, "B1")
    room = env.new_room()
    env.set_time(D1)
    _play_b1(env, room)
    _claim_all(env, room)
    snap = _snapshot(env, room)
    _assert_matches_baseline(snap, baseline, "correlation replay")

    scenario_id = f"bluegold-{SCENARIO_SEED}"
    news_events = [event for event in snap["events"] if event["kind"].startswith("news_")]
    corr_ids = {event["correlation_id"] for event in news_events}
    expected = {
        str(card_correlation_id(scenario_id, key))
        for key in ("tender", "brief", "warning", "receipts", "notice", "quote_result", "result", "review")
    }
    expected |= {
        str(variant_correlation_id(scenario_id, key, "public"))
        for key in ("tender", "notice", "result")
    }
    expected |= {
        str(variant_correlation_id(scenario_id, key, role))
        for key, roles in (
            ("brief", ("bluegold", "bank", "logistics", "broker")),
            ("warning", ("bluegold",)),
            ("receipts", ("bluegold", "bank", "logistics")),
            ("quote_result", ("bluegold",)),
            ("review", ("bluegold", "bank", "logistics", "broker")),
        )
        for role in roles
    }
    expected |= {
        str(broadcast_correlation_id(scenario_id, key, "public"))
        for key in ("tender", "notice", "result")
    }
    expected |= {
        str(delivery_correlation_id(scenario_id, key, role, ACTORS[role], reason))
        for key, roles, reason in (
            ("brief", ("bluegold", "bank", "logistics", "broker"), "SCENARIO_BRIEF"),
            ("warning", ("bluegold",), "BROKER_TIP"),
            ("receipts", ("bluegold", "bank", "logistics"), "EXTERNAL_RECEIPT"),
            ("quote_result", ("bluegold",), "NPC_QUOTE_RESULT"),
            ("review", ("bluegold", "bank", "logistics", "broker"), "PERSONAL_REVIEW"),
        )
        for role in roles
    }
    assert expected.issubset(corr_ids)
    # No event is left without a business correlation id; no duplicate news
    # broadcast per (card, variant) beyond the single broadcast event.
    assert all(event["correlation_id"] for event in news_events)
    broadcast_payloads = [event["payload"] for event in snap["events"] if event["kind"] == "news_broadcasted"]
    assert len(broadcast_payloads) == 3
    assert {payload["delivered_count"] for payload in broadcast_payloads} == {5}
