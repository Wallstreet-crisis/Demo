"""P4 closure audit: company state, world-event candidates and news delivery.

All tests run against real SQLite files in ``tmp_path`` with real services.
The only stubs are the offline common-bot model decision (no network) and the
failure/broadcast callbacks used to simulate process crashes at known points.
"""
from __future__ import annotations

import asyncio
import json
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest


@pytest.fixture(autouse=True)
def _legacy_news_timing(monkeypatch):
    from news_time_legacy import pin_legacy

    pin_legacy(monkeypatch)

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.domain.events.envelope import EventEnvelopeJson
from ifrontier.domain.events.types import EventType
from ifrontier.infra.sqlite import companies, db, news as news_db
from ifrontier.infra.sqlite import news_chain as chain_db
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.schema import init_schema
from ifrontier.infra.sqlite.securities import (
    assert_symbol_tradable,
    get_security,
    upsert_security,
)
from ifrontier.services import company_facts, company_news, scenario_rules
from ifrontier.services.company_facts import (
    SOURCE_CONFIRMED_WORLD_EVENT,
    SOURCE_PAYMENT_RECEIPT,
    approve_company_disclosure,
    record_company_fact,
)
from ifrontier.services.news import NewsService
from ifrontier.services.news_tick import (
    CHAIN_FINALIZED_EVENT,
    CHAIN_NOTIFIED_EVENT,
    SCENARIO_SETTLED_EVENT,
    NewsTickEngine,
    chain_finalized_event_id,
    chain_notified_event_id,
    scenario_settled_event_id,
)

NOW = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
USERS = ("user:alice", "user:bob", "bot:ret:1", "user:secretary:no-access")


def _t(seconds: int) -> datetime:
    return NOW + timedelta(seconds=seconds)


def _count(sql: str, params: tuple = ()) -> int:
    return int(get_connection().execute(sql, params).fetchone()[0])


def _events(event_type: str) -> list[dict]:
    rows = get_connection().execute(
        "SELECT event_id, event_type, occurred_at, correlation_id, payload_json "
        "FROM events WHERE event_type = ? ORDER BY occurred_at ASC, rowid ASC",
        (event_type,),
    ).fetchall()
    return [
        {
            "event_id": row["event_id"],
            "occurred_at": row["occurred_at"],
            "correlation_id": row["correlation_id"],
            "payload": json.loads(row["payload_json"] or "{}"),
        }
        for row in rows
    ]


def _bot_decisions() -> int:
    return _count(
        "SELECT COUNT(*) FROM events WHERE event_type IN "
        "('ai.commonbot.decision','EventType.AI_COMMONBOT_DECISION')"
    )


@pytest.fixture
def room(tmp_path, monkeypatch):
    room_id = f"world-news-{uuid4().hex[:10]}"
    monkeypatch.setattr(db, "_get_db_path", lambda rid: tmp_path / f"{rid}.db")
    # Offline: never call a real model from the common-bot decision path.
    monkeypatch.setattr(
        "ifrontier.services.commonbot._llm_decide_from_news", lambda **kwargs: None
    )
    token = room_id_var.set(room_id)
    try:
        init_schema()
        for user_id in USERS:
            news_db.create_user(user_id)
        upsert_security(symbol="AAA", sector="TECH", status="TRADABLE", seed_price=10.0)
        upsert_security(symbol="BBB", sector="TECH", status="TRADABLE", seed_price=20.0)
        yield room_id
    finally:
        close_connection(room_id)
        room_id_var.reset(token)


def _engine() -> tuple[SqliteEventStore, NewsService, NewsTickEngine]:
    store = SqliteEventStore()
    news = NewsService(store)
    engine = NewsTickEngine(
        store,
        news,
        small_news_interval_seconds=10**9,
        chain_interval_seconds=10**9,
    )
    # Keep periodic world spawns out of deterministic closure tests.
    engine._last_small_news_at = NOW + timedelta(days=30)
    engine._last_chain_at = NOW + timedelta(days=30)
    return store, news, engine


def _fact(
    event_id: str,
    *,
    state: str = "DEFAULTED",
    symbol: str = "AAA",
    source_type: str = SOURCE_PAYMENT_RECEIPT,
    occurred_at: datetime | None = None,
    now: datetime | None = None,
    reason: str = "Missed scheduled payment",
    evidence: dict | None = None,
):
    return record_company_fact(
        event_id=event_id,
        source_type=source_type,
        company_id=f"issuer:{symbol}",
        symbol=symbol,
        state=state,
        occurred_at=occurred_at or _t(0),
        reason=reason,
        evidence=evidence if evidence is not None else {"receipt_id": event_id, "paid": False},
        now=now or _t(1),
    )


def _approve(
    event_id: str,
    *,
    disclosed_at: datetime,
    public_reason: str = "Public notice",
    now: datetime | None = None,
    public_state: str | None = None,
):
    return approve_company_disclosure(
        event_id=event_id,
        approved_by="system:disclosure",
        disclosed_at=disclosed_at,
        public_reason=public_reason,
        public_state=public_state,
        now=now or disclosed_at,
    )


def _scenario_card(
    *,
    scheduled_at: datetime,
    world_v1: dict | None = None,
    failure_outcome: dict | None = None,
    text: str = "success text",
    kind: str = "RUMOR",
    parent_card_id: str | None = None,
    activation_prob: float = 1.0,
) -> str:
    card_id = f"scenario:{uuid4()}"
    news_db.save_news(
        card_id=card_id,
        kind=kind,
        publisher_id="system",
        text=text,
        symbols=["AAA"],
        tags=["scenario"],
        parent_card_id=parent_card_id,
        activation_prob=activation_prob,
        scheduled_at=scheduled_at.astimezone(timezone.utc).isoformat(),
        success_criteria={"world_v1": world_v1} if world_v1 is not None else {},
        failure_outcome=failure_outcome,
        scenario_id=f"scenario:{uuid4()}",
    )
    return card_id


def _card_text(card_id: str) -> list[str]:
    """All emitted versions of a card (broadcast is a separate, later step)."""
    rows = get_connection().execute(
        "SELECT text FROM news WHERE card_id = ? AND variant_id IS NOT NULL "
        "ORDER BY rowid ASC",
        (card_id,),
    ).fetchall()
    return [str(row["text"]) for row in rows]


def _feed_texts() -> list[str]:
    return [str(row.text) for row in news_db.list_news(limit=500)]


def _claim_claimed(card_id: str, *, age_seconds: int | None = None) -> None:
    """Mark a scenario card as claimed, optionally backdating the claim lease."""
    assert news_db.claim_scenario_card(card_id) is True
    if age_seconds is not None:
        stamp = (datetime.now(timezone.utc) - timedelta(seconds=age_seconds)).isoformat()
        conn = get_connection()
        with conn:
            conn.execute(
                "UPDATE news SET activated_at = ? WHERE card_id = ? AND variant_id IS NULL",
                (stamp, card_id),
            )


class _BotRecorder:
    """Offline common-bot stub that records public inputs and persists decisions."""

    def __init__(self, store: SqliteEventStore) -> None:
        self.store = store
        self.calls: list[dict] = []

    def __call__(self, **kwargs):
        self.calls.append(dict(kwargs))
        decision = EventEnvelopeJson(
            event_id=uuid4(),
            event_type=str(EventType.AI_COMMONBOT_DECISION),
            occurred_at=NOW,
            correlation_id=kwargs.get("correlation_id"),
            actor={"agent_id": kwargs.get("bot_id")},
            payload={
                "bot_id": kwargs.get("bot_id"),
                "symbol": kwargs.get("symbol"),
                "action": "HOLD",
            },
        )
        self.store.append(decision)
        return decision, None


# ---------------------------------------------------------------------------
# 1. Company state: exit is terminal; old plots/orders/news cannot revive it
# ---------------------------------------------------------------------------


def test_exited_issuer_is_terminal_and_blocks_new_trading_and_periodic_news(room):
    exit_result = _fact(
        "world:aaa:exit",
        state="EXITED",
        source_type=SOURCE_CONFIRMED_WORLD_EVENT,
        occurred_at=_t(0),
        now=_t(0),
        reason="Confirmed exit",
    )
    assert exit_result.applied is True
    assert companies.current_company("AAA")["state"] == "EXITED"
    assert get_security("AAA").status == "HALTED"

    # Late evidence is retained for history but never reopens the issuer.
    late = _fact(
        "world:aaa:late-operating",
        state="OPERATING",
        source_type=SOURCE_CONFIRMED_WORLD_EVENT,
        occurred_at=_t(-30),
        now=_t(1),
        reason="Earlier operating confirmation",
    )
    assert late.outcome == companies.FACT_OUTCOME_LATE
    assert companies.current_company("AAA")["state"] == "EXITED"

    # Every revival path is rejected: trusted fact, legacy writer, pool reload.
    with pytest.raises(companies.CompanyAlreadyExitedError):
        _fact(
            "world:aaa:revive",
            state="OPERATING",
            source_type=SOURCE_CONFIRMED_WORLD_EVENT,
            occurred_at=_t(5),
            now=_t(6),
            reason="Attempted rescue after exit",
        )
    with pytest.raises(companies.CompanyAlreadyExitedError):
        companies.record_state(
            symbol="AAA", state="OPERATING", event_id="legacy:revive",
            reason="legacy resurrect", now=_t(5),
        )
    upsert_security(symbol="AAA", sector="TECH", status="TRADABLE", seed_price=10.0)
    assert get_security("AAA").status == "HALTED"
    with pytest.raises(ValueError, match="halted"):
        assert_symbol_tradable("AAA")

    # No new system news/chain may be generated for the exited issuer.  Halt the
    # other symbols so the periodic spawn has no eligible target at all.
    conn = get_connection()
    with conn:
        conn.execute("UPDATE securities SET status = 'HALTED' WHERE symbol != 'AAA'")
    _store, _news, engine = _engine()
    engine._last_small_news_at = None
    engine._last_chain_at = None
    spawned = asyncio.run(engine._periodic_spawn(now=_t(10)))
    assert spawned == []
    assert _count("SELECT COUNT(*) FROM news") == 0

    # A public rumour claiming an exit never becomes a company fact either.
    _store, news, _engine2 = _engine()
    card_id, _ = news.create_card(
        kind="RUMOR",
        image_anchor_id=None,
        image_uri=None,
        truth_payload={"claim": "BBB EXITED"},
        symbols=["BBB"],
        tags=["rumor"],
        actor_id="user:rumor",
        now=_t(11),
    )
    variant_id, _ = news.emit_variant(
        card_id=card_id, author_id="user:rumor", text="BBB EXITED.", now=_t(11)
    )
    news.broadcast_variant(
        variant_id=variant_id,
        channel="GLOBAL_MANDATORY",
        visibility_level="NORMAL",
        actor_id="user:rumor",
        now=_t(11),
    )
    assert companies.current_company("BBB")["state"] == "OPERATING"
    assert companies.list_company_fact_rows("BBB") == []
    assert [row["state"] for row in companies.list_company_history("BBB")] == ["OPERATING"]


def test_exited_company_cancels_guarded_plot_and_blocks_descendants(room):
    _fact(
        "world:aaa:exit-plot",
        state="EXITED",
        source_type=SOURCE_CONFIRMED_WORLD_EVENT,
        occurred_at=_t(0),
        now=_t(0),
        reason="Confirmed exit",
    )
    store, news, engine = _engine()
    guarded = _scenario_card(
        scheduled_at=_t(-5),
        kind="WORLD_EVENT",
        world_v1={"company_state": {"symbol": "AAA", "state": "OPERATING"}},
        failure_outcome={"text": "The order for AAA was cancelled: issuer exited."},
        text="AAA wins a new order",
    )
    child = _scenario_card(
        scheduled_at=_t(-4),
        parent_card_id=guarded,
        text="AAA delivery milestone",
    )
    events = asyncio.run(engine._tick_scenario_cards(now=_t(2), limit=20))
    assert events
    assert news_db.get_scenario_state(guarded) == {
        "scenario_outcome": "FAILURE",
        "is_suppressed": False,
    }
    assert _card_text(guarded) == ["The order for AAA was cancelled: issuer exited."]
    assert "AAA wins a new order" not in _feed_texts()
    # The child cannot borrow the failed parent's success direction.
    assert news_db.get_scenario_state(child)["scenario_outcome"] == "SUPPRESSED"
    assert not news_db.has_variant(child)
    assert _events(SCENARIO_SETTLED_EVENT)


# ---------------------------------------------------------------------------
# 2. World-event candidates: only a real success broadcast is a premise
# ---------------------------------------------------------------------------


def test_failed_alternative_report_is_not_a_successful_broadcast(room):
    _store, _news, engine = _engine()
    failed = _scenario_card(
        scheduled_at=_t(-10),
        kind="WORLD_EVENT",
        world_v1={"min_cash": {"account_id": "no-such-account", "amount": 1000}},
        failure_outcome={"text": "The auction was cancelled; the mine stays unsold."},
        text="The auction opened",
    )
    asyncio.run(engine._tick_scenario_cards(now=_t(0), limit=20))
    assert news_db.get_scenario_state(failed)["scenario_outcome"] == "FAILURE"
    assert _card_text(failed) == ["The auction was cancelled; the mine stays unsold."]

    # The alternative report was broadcast under the same card id, but it must
    # not satisfy a premise that the auction *opened*.
    dependent = _scenario_card(
        scheduled_at=_t(-5),
        kind="WORLD_EVENT",
        world_v1={"requires_broadcast_card": failed},
        failure_outcome={"text": "Bid preparation cancelled: no valid auction."},
        text="Bid preparation started",
    )
    asyncio.run(engine._tick_scenario_cards(now=_t(1), limit=20))
    assert news_db.get_scenario_state(dependent)["scenario_outcome"] == "FAILURE"
    assert _card_text(dependent) == ["Bid preparation cancelled: no valid auction."]
    assert "Bid preparation started" not in _feed_texts()

    # Excluding a card whose success event never happened must not suppress the
    # independent branch merely because its alternative report was broadcast.
    independent = _scenario_card(
        scheduled_at=_t(-1),
        world_v1={"excludes_broadcast_card": failed},
        text="Independent branch still runs",
    )
    asyncio.run(engine._tick_scenario_cards(now=_t(2), limit=20))
    assert news_db.get_scenario_state(independent)["scenario_outcome"] == "SUCCESS"
    assert _card_text(independent) == ["Independent branch still runs"]

    # Control: a real success broadcast does satisfy requires_broadcast_card.
    successful = _scenario_card(
        scheduled_at=_t(-10),
        kind="WORLD_EVENT",
        text="The auction opened for real",
    )
    asyncio.run(engine._tick_scenario_cards(now=_t(3), limit=20))
    assert news_db.get_scenario_state(successful)["scenario_outcome"] == "SUCCESS"
    needs_real = _scenario_card(
        scheduled_at=_t(-1),
        world_v1={"requires_broadcast_card": successful},
        failure_outcome={"text": "No real auction broadcast."},
        text="Dependent on the real auction",
    )
    asyncio.run(engine._tick_scenario_cards(now=_t(4), limit=20))
    assert news_db.get_scenario_state(needs_real)["scenario_outcome"] == "SUCCESS"
    assert _card_text(needs_real) == ["Dependent on the real auction"]


def test_unbroadcast_version_is_not_a_premise_and_waiting_is_not_success(room):
    _store, _news, engine = _engine()
    silent = _scenario_card(scheduled_at=_t(-5), text="A quiet report")
    asyncio.run(engine._tick_scenario_cards(now=_t(0), limit=20))
    assert news_db.get_scenario_state(silent)["scenario_outcome"] == "SUCCESS"
    assert news_db.has_variant(silent)
    assert _events("EventType.NEWS_BROADCASTED") == []
    assert _events("news.broadcasted") == []

    needs_broadcast = _scenario_card(
        scheduled_at=_t(-1),
        world_v1={"requires_broadcast_card": silent},
        failure_outcome={"text": "Quiet report never aired."},
        text="Follow-up only after it aired",
    )
    asyncio.run(engine._tick_scenario_cards(now=_t(1), limit=20))
    assert news_db.get_scenario_state(needs_broadcast)["scenario_outcome"] == "FAILURE"
    assert _card_text(needs_broadcast) == ["Quiet report never aired."]


# ---------------------------------------------------------------------------
# 3. True state vs approved disclosure vs public feed / bots / history
# ---------------------------------------------------------------------------


def test_internal_fact_disclosure_projection_and_public_history_are_separate(room, monkeypatch):
    secret_reason = "INTERNAL_REASON_91ab"
    _fact(
        "receipt:aaa:secret",
        state="DEFAULTED",
        occurred_at=_t(0),
        now=_t(1),
        reason=secret_reason,
        evidence={
            "receipt_id": "receipt:aaa:secret",
            "paid": False,
            "secret_marker": "EVIDENCE_ONLY_55cc",
        },
    )
    store, news, engine = _engine()
    reactions: list[str] = []

    def _react(broadcast_event, force=False):
        reactions.append(str(broadcast_event.payload.get("variant_id") or ""))
        return []

    monkeypatch.setattr(
        engine._commonbot_emergency_runner, "maybe_react", _react
    )

    # Nothing public before approval, including the public feed and bot inbox.
    asyncio.run(engine.tick(now=_t(30), limit=50))
    assert _feed_texts() == []
    for user_id in USERS:
        assert news_db.list_inbox(user_id, limit=50) == []
    assert reactions == []
    assert _events("EventType.NEWS_BROADCASTED") == []
    assert company_facts.get_company_state_at("AAA", as_of=_t(30), audience="public") is None
    assert company_facts.get_company_state_at("AAA", as_of=_t(30), audience="internal")["state"] == "DEFAULTED"

    _approve(
        "receipt:aaa:secret",
        disclosed_at=_t(60),
        public_reason="Public notice: missed coupon payment",
        now=_t(45),
    )
    # Approved but not yet at the public entitlement time: still nothing.
    asyncio.run(engine.tick(now=_t(59), limit=50))
    assert _feed_texts() == []
    assert reactions == []

    asyncio.run(engine.tick(now=_t(60), limit=50))
    assert len(_feed_texts()) == 1
    assert reactions == [str(news_db.list_news(limit=10)[0].variant_id)]
    feed_item = news_db.list_news(limit=10)[0]
    assert feed_item.kind == "DISCLOSURE"
    assert feed_item.published_at == _t(60).isoformat()
    card = news_db.get_main_card(feed_item.card_id)
    assert set(card.truth_payload) == {
        "disclosure_id", "symbol", "state", "reason", "occurred_at", "disclosed_at", "kind"
    }
    exposure = json.dumps(
        {
            "feed": _feed_texts(),
            "cards": [card.truth_payload],
            "inboxes": {uid: news_db.list_inbox(uid, limit=50) for uid in USERS},
        },
        ensure_ascii=False,
        default=str,
    )
    for forbidden in (
        "receipt:aaa:secret",
        "issuer:AAA",
        "EVIDENCE_ONLY_55cc",
        secret_reason,
        "PAYMENT_RECEIPT",
        "system:disclosure",
    ):
        assert forbidden not in exposure

    # Publication is a projection: it changes neither the trusted state nor the
    # company history, and bots only receive the public text.
    assert companies.current_company("AAA")["state"] == "DEFAULTED"
    assert [row["state"] for row in companies.list_company_history("AAA")] == [
        "OPERATING",
        "DEFAULTED",
    ]
    assert news_db.list_inbox("bot:ret:1", limit=50)

    # A later exit is disclosed later and never rewrites the earlier report.
    _fact(
        "world:aaa:exit-later",
        state="EXITED",
        source_type=SOURCE_CONFIRMED_WORLD_EVENT,
        occurred_at=_t(120),
        now=_t(121),
        reason="Confirmed exit",
    )
    _approve(
        "world:aaa:exit-later",
        disclosed_at=_t(120),
        public_reason="Public notice: trading halted after exit",
        now=_t(121),
    )
    asyncio.run(engine.tick(now=_t(120), limit=50))
    feed_after = news_db.list_news(limit=10)
    assert len(feed_after) == 2
    old_row = next(row for row in feed_after if row.card_id == feed_item.card_id)
    assert old_row.text == feed_item.text
    assert old_row.published_at == _t(60).isoformat()
    old_card = news_db.get_main_card(feed_item.card_id)
    assert old_card.truth_payload == card.truth_payload
    assert [p["state"] for p in company_facts.list_public_disclosures("AAA", as_of=_t(60))] == [
        "DEFAULTED"
    ]
    assert [p["state"] for p in company_facts.list_public_disclosures("AAA", as_of=_t(120))] == [
        "DEFAULTED",
        "EXITED",
    ]
    assert company_facts.get_company_state_at("AAA", as_of=_t(60), audience="public")["state"] == "DEFAULTED"
    # The exit fact was recorded at t=121; internal reconstruction respects that
    # ingestion knowledge cutoff, while its stored occurrence time stays t=120.
    assert company_facts.get_company_state_at("AAA", as_of=_t(120), audience="internal")["state"] == "DEFAULTED"
    assert company_facts.get_company_state_at("AAA", as_of=_t(121), audience="internal")["state"] == "EXITED"


# ---------------------------------------------------------------------------
# 4. Private message -> public disclosure -> correction, with cutoffs
# ---------------------------------------------------------------------------


def test_private_report_then_public_correction_preserves_versions_and_cutoffs(room):
    store, news, _engine2 = _engine()
    card_id, _ = news.create_card(
        kind="RUMOR",
        image_anchor_id=None,
        image_uri=None,
        truth_payload={"claim": "AAA will exit"},
        symbols=["BBB"],
        tags=["private"],
        actor_id="user:alice",
        now=_t(0),
    )
    original_id, _ = news.emit_variant(
        card_id=card_id,
        author_id="user:alice",
        text="Private draft: AAA will exit next week.",
        now=_t(0),
    )
    news.deliver_variant(
        variant_id=original_id,
        to_player_id="user:alice",
        from_actor_id="user:alice",
        visibility_level="PRIVATE",
        delivery_reason="PURCHASED",
        now=_t(0),
    )
    # Private only: not in the public feed, not in other inboxes, no bot input.
    assert _feed_texts() == []
    assert len(news_db.list_inbox("user:alice", limit=50)) == 1
    for other in ("user:bob", "bot:ret:1", "user:secretary:no-access"):
        assert news_db.list_inbox(other, limit=50) == []
    assert _bot_decisions() == 0

    # The holder publishes the original version at t=10.
    news.broadcast_variant(
        variant_id=original_id,
        channel="GLOBAL_MANDATORY",
        visibility_level="NORMAL",
        actor_id="user:alice",
        now=_t(10),
    )
    assert _feed_texts() == ["Private draft: AAA will exit next week."]
    assert news_db.list_news(limit=10)[0].published_at == _t(10).isoformat()

    # A correction is appended as a new version; the original stays intact.
    correction_id, _ = news.mutate_variant(
        parent_variant_id=original_id,
        editor_id="user:alice",
        new_text="Correction: the earlier report is withdrawn; AAA remains operating.",
        now=_t(20),
    )
    assert news_db.get_variant(correction_id)["parent_variant_id"] == original_id
    original_before = dict(news_db.get_variant(original_id))
    news.broadcast_variant(
        variant_id=correction_id,
        channel="GLOBAL_MANDATORY",
        visibility_level="NORMAL",
        actor_id="user:alice",
        now=_t(20),
    )

    feed = news_db.list_news(limit=10)
    assert [row.text for row in feed] == [
        "Correction: the earlier report is withdrawn; AAA remains operating.",
        "Private draft: AAA will exit next week.",
    ]
    assert [row.published_at for row in feed] == [_t(20).isoformat(), _t(10).isoformat()]
    original_after = dict(news_db.get_variant(original_id))
    assert original_after["text"] == original_before["text"]
    assert original_after["card_id"] == original_before["card_id"]

    # Knowledge cutoff: the original broadcast happened at t=10, the correction
    # at t=20; no future version is attributable to the earlier time.
    broadcasts = _events("EventType.NEWS_BROADCASTED")
    by_variant = {ev["payload"]["variant_id"]: ev["occurred_at"] for ev in broadcasts}
    assert by_variant[original_id] == _t(10).isoformat()
    assert by_variant[correction_id] == _t(20).isoformat()
    earlier = [
        ev for ev in broadcasts if ev["occurred_at"] <= _t(10).isoformat()
    ]
    assert [ev["payload"]["variant_id"] for ev in earlier] == [original_id]

    # Public/private scopes stay separate and each recipient has one copy of
    # each broadcast version.
    bob_inbox = news_db.list_inbox("user:bob", limit=50)
    assert sorted(item["variant_id"] for item in bob_inbox) == sorted(
        [original_id, correction_id]
    )
    alice_inbox = news_db.list_inbox("user:alice", limit=50)
    # Alice holds the private purchase plus the two public versions.
    assert {item["variant_id"] for item in alice_inbox} == {original_id, correction_id}
    assert len(alice_inbox) == 3

    # News text, even a "withdrawal", is not a company fact.
    assert companies.current_company("BBB")["state"] == "OPERATING"
    assert companies.list_company_fact_rows("BBB") == []
    assert company_facts.get_company_state_at("BBB", as_of=_t(30), audience="public") is None


# ---------------------------------------------------------------------------
# 5. Idempotent delivery / broadcast / publishing under retries and concurrency
# ---------------------------------------------------------------------------


def test_duplicate_delivery_and_disclosure_publication_are_idempotent(room):
    store, news, _engine2 = _engine()
    card_id, _ = news.create_card(
        kind="LEAK",
        image_anchor_id=None,
        image_uri=None,
        truth_payload={"note": "private"},
        symbols=["AAA"],
        tags=["test"],
        actor_id="system",
        now=_t(0),
    )
    variant_id, _ = news.emit_variant(
        card_id=card_id, author_id="system", text="Granted version", now=_t(0)
    )
    first_delivery, first_event = news.deliver_variant(
        variant_id=variant_id,
        to_player_id="user:alice",
        from_actor_id="system",
        visibility_level="NORMAL",
        delivery_reason="SYSTEM_GRANT",
        now=_t(1),
    )
    second_delivery, second_event = news.deliver_variant(
        variant_id=variant_id,
        to_player_id="user:alice",
        from_actor_id="system",
        visibility_level="NORMAL",
        delivery_reason="SYSTEM_GRANT",
        now=_t(2),
    )
    assert second_delivery == first_delivery
    assert second_event is None
    assert _count(
        "SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ? AND to_player_id = 'user:alice'",
        (variant_id,),
    ) == 1
    assert len(_events("EventType.NEWS_DELIVERED")) == 1

    # Company disclosure publication under repeated ticks: one card/version,
    # one broadcast, one delivery per reader.
    _fact(
        "receipt:aaa:tick-idem",
        state="DEFAULTED",
        occurred_at=_t(0),
        now=_t(1),
    )
    _approve(
        "receipt:aaa:tick-idem",
        disclosed_at=_t(30),
        public_reason="Public notice: missed coupon payment",
        now=_t(20),
    )
    store, news, engine = _engine()
    reactions: list[str] = []

    def _react(broadcast_event, force=False):
        reactions.append(str(broadcast_event.payload.get("variant_id") or ""))
        return []

    engine._commonbot_emergency_runner.maybe_react = _react  # type: ignore[method-assign]
    first = asyncio.run(engine.tick(now=_t(30), limit=50))
    assert [entry["status"] for entry in first["company_disclosures"]] == [
        company_news.STATUS_PUBLISHED
    ]
    for offset in (31, 32, 60):
        again = asyncio.run(engine.tick(now=_t(offset), limit=50))
        assert again["company_disclosures"] == []
    disclosure_cards = _count(
        "SELECT COUNT(*) FROM news WHERE kind = 'DISCLOSURE' AND variant_id IS NULL"
    )
    assert disclosure_cards == 1
    assert _count(
        "SELECT COUNT(*) FROM news WHERE kind = 'DISCLOSURE' AND variant_id IS NOT NULL"
    ) == 1
    assert len(_events("EventType.NEWS_BROADCASTED")) == 1
    assert len(reactions) == 1
    assert _count("SELECT COUNT(*) FROM news_deliveries WHERE variant_id IN "
                  "(SELECT variant_id FROM news WHERE kind = 'DISCLOSURE')") == len(USERS)


def test_concurrent_company_disclosure_publication_creates_one_public_version(room):
    _fact(
        "receipt:aaa:concurrent-publish",
        state="DEFAULTED",
        occurred_at=_t(0),
        now=_t(1),
    )
    _approve(
        "receipt:aaa:concurrent-publish",
        disclosed_at=_t(30),
        public_reason="Public notice: missed coupon payment",
        now=_t(20),
    )
    room_id = room_id_var.get()
    barrier = threading.Barrier(2)
    outcomes: list[object] = [None, None]
    errors: list[BaseException | None] = [None, None]

    def worker(index: int) -> None:
        room_id_var.set(room_id)
        try:
            store = SqliteEventStore()
            service = NewsService(store)
            barrier.wait(timeout=10)
            outcomes[index] = company_news.publish_ready_company_disclosures(
                now=_t(30), news_service=service, event_store=store
            )
        except BaseException as exc:  # pragma: no cover - asserted below
            errors[index] = exc
        finally:
            close_connection(room_id)

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert all(not thread.is_alive() for thread in threads)
    assert errors == [None, None], errors
    # Work may be split between the two publishers (one creates the version,
    # the other broadcasts it), but neither may create a duplicate public
    # version, broadcast or delivery.  Each reports what it actually did.
    statuses = [
        outcome.status for result in outcomes if result for outcome in result
    ]
    assert set(statuses) <= {
        company_news.STATUS_ALREADY_PUBLISHED,
        company_news.STATUS_PUBLISHED,
    }
    assert company_news.STATUS_PUBLISHED in statuses
    assert _count("SELECT COUNT(*) FROM news WHERE kind = 'DISCLOSURE'") == 2
    assert len(_events("EventType.NEWS_BROADCASTED")) == 1
    assert _count("SELECT COUNT(*) FROM news_deliveries") == len(USERS)
    assert len(_feed_texts()) == 1


# ---------------------------------------------------------------------------
# 6. News-chain quota and crash recovery (omen + resolution)
# ---------------------------------------------------------------------------


def _due_chain(chain_id: str, now: datetime) -> dict:
    for chain in chain_db.list_due_chains(now.isoformat(), limit=200):
        if chain["chain_id"] == chain_id:
            return chain
    raise AssertionError(f"chain {chain_id} is not due at {now.isoformat()}")


def test_chain_omen_crash_retry_reuses_round_and_never_double_charges_quota(room, monkeypatch):
    store, news, engine = _engine()

    async def _no_react(**kwargs):
        return []

    monkeypatch.setattr(
        engine._commonbot_emergency_runner, "react_to_delivery", _no_react
    )
    started = engine.start_chain(
        kind="WORLD_EVENT",
        actor_id="system",
        t0_seconds=600,
        omen_interval_seconds=10,
        abort_probability=0.0,
        grant_count=2,
        seed=7,
        symbols=["BBB"],
        now=NOW,
    )
    chain_id = started["chain_id"]
    chain_db.add_suppression_budget(chain_id, 1.0)
    assert chain_db.get_news_chain(chain_id).grant_count == 2

    real_update = chain_db.update_next_omen

    def _crash_after_delivery(*args, **kwargs):
        raise RuntimeError("simulated crash after omen delivery")

    monkeypatch.setattr(chain_db, "update_next_omen", _crash_after_delivery)
    with pytest.raises(RuntimeError, match="simulated crash"):
        asyncio.run(
            engine._tick_one_chain(now=_t(1), chain=_due_chain(chain_id, _t(1)))
        )

    def _round_state() -> tuple[int, int, int, int, float]:
        return (
            _count("SELECT COUNT(*) FROM news WHERE kind = 'OMEN' AND variant_id IS NULL"),
            _count("SELECT COUNT(*) FROM news WHERE kind = 'OMEN' AND variant_id IS NOT NULL"),
            _count("SELECT COUNT(*) FROM news_deliveries"),
            int(chain_db.get_news_chain(chain_id).suppression_budget_grants),
            float(chain_db.get_news_chain(chain_id).suppression_budget_total),
        )

    after_crash = _round_state()
    # 1 omen card, 1 version, 1 granted delivery (2 requested - 1 suppressed),
    # suppression budget consumed exactly once.
    assert after_crash == (1, 1, 1, 0, 1.0)
    assert chain_db.get_news_chain(chain_id).next_publish_at == NOW.isoformat()

    monkeypatch.setattr(chain_db, "update_next_omen", real_update)
    retry = asyncio.run(
        engine._tick_one_chain(now=_t(2), chain=_due_chain(chain_id, _t(2)))
    )
    omen_actions = [a for a in retry["actions"] if a["type"] == "omen_emitted"]
    assert len(omen_actions) == 1
    assert omen_actions[0]["suppressed"] == 1
    assert len(omen_actions[0]["delivered_to"]) == 1
    # No second card/version/delivery and no second quota charge.
    assert _round_state() == after_crash
    assert chain_db.get_news_chain(chain_id).next_publish_at == _t(11).isoformat()
    assert len(_events("EventType.NEWS_CARD_CREATED")) == 2  # major + first omen card

    # A later round is a new business round: suppression budget is exhausted,
    # so both candidates are eligible for the new omen version.
    later = asyncio.run(
        engine._tick_one_chain(now=_t(12), chain=_due_chain(chain_id, _t(12)))
    )
    later_omens = [a for a in later["actions"] if a["type"] == "omen_emitted"]
    assert len(later_omens) == 1
    assert later_omens[0]["suppressed"] == 0
    assert _count("SELECT COUNT(*) FROM news WHERE kind = 'OMEN' AND variant_id IS NULL") == 2
    assert _count("SELECT COUNT(*) FROM news WHERE kind = 'OMEN' AND variant_id IS NOT NULL") == 2


def test_chain_resolution_crash_is_atomic_and_recovery_notifies_once(room, monkeypatch):
    store, news, engine = _engine()
    recorder = _BotRecorder(store)
    monkeypatch.setattr(
        "ifrontier.services.commonbot_emergency.run_commonbot_for_earnings", recorder
    )
    started = engine.start_chain(
        kind="WORLD_EVENT",
        actor_id="system",
        t0_seconds=30,
        omen_interval_seconds=10,
        abort_probability=0.0,
        grant_count=0,
        seed=11,
        symbols=["BBB"],
        now=NOW,
    )
    chain_id = started["chain_id"]
    major_card_id = started["major_card_id"]

    # 1) Crash inside the finalize transaction: variant/resolve/truth roll back.
    real_resolve = chain_db.resolve_chain
    attempts = {"resolve": 0}

    def _crash_resolve(*args, **kwargs):
        attempts["resolve"] += 1
        if attempts["resolve"] == 1:
            raise RuntimeError("simulated crash before resolve committed")
        return real_resolve(*args, **kwargs)

    monkeypatch.setattr(chain_db, "resolve_chain", _crash_resolve)
    with pytest.raises(RuntimeError, match="simulated crash before resolve"):
        asyncio.run(
            engine._tick_one_chain(now=_t(31), chain=_due_chain(chain_id, _t(31)))
        )
    assert chain_db.get_news_chain(chain_id).phase == "INCUBATING"
    assert news_db.list_variants_by_card(major_card_id) == []
    assert _events("EventType.NEWS_TRUTH_REVEALED") == []
    assert _events(CHAIN_FINALIZED_EVENT) == []
    assert _events("EventType.NEWS_BROADCASTED") == []

    # 2) Crash after the atomic finalize commit but before public broadcast.
    real_broadcast = news.broadcast_variant
    attempts["broadcast"] = 0

    def _crash_broadcast(*args, **kwargs):
        attempts["broadcast"] += 1
        if attempts["broadcast"] == 1:
            raise RuntimeError("simulated crash before broadcast")
        return real_broadcast(*args, **kwargs)

    monkeypatch.setattr(news, "broadcast_variant", _crash_broadcast)
    with pytest.raises(RuntimeError, match="simulated crash before broadcast"):
        asyncio.run(
            engine._tick_one_chain(now=_t(32), chain=_due_chain(chain_id, _t(32)))
        )
    assert chain_db.get_news_chain(chain_id).phase == "RESOLVED"
    final_variants = news_db.list_variants_by_card(major_card_id)
    assert len(final_variants) == 1
    finalized_markers = _events(CHAIN_FINALIZED_EVENT)
    assert len(finalized_markers) == 1
    assert finalized_markers[0]["payload"]["final_variant_id"] == final_variants[0]["variant_id"]
    assert finalized_markers[0]["payload"]["broadcast_required"] is True
    assert _events(CHAIN_NOTIFIED_EVENT) == []
    assert _events("EventType.NEWS_BROADCASTED") == []
    assert recorder.calls == []

    # 3) Recovery: the finalized-but-unnotified chain is broadcast and bots run
    #    exactly once, at the real notification time.
    recovery = asyncio.run(engine.tick(now=_t(33), limit=50))
    assert recovery["spawned_events"]
    broadcasts = _events("EventType.NEWS_BROADCASTED")
    assert len(broadcasts) == 1
    assert broadcasts[0]["occurred_at"] == _t(33).isoformat()
    assert broadcasts[0]["payload"]["variant_id"] == final_variants[0]["variant_id"]
    assert _events(CHAIN_NOTIFIED_EVENT)
    assert len(_events(CHAIN_FINALIZED_EVENT)) == 1
    assert len(recorder.calls) == 6  # six default cohorts x one symbol
    assert _bot_decisions() == 6
    assert _count("SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ?",
                  (final_variants[0]["variant_id"],)) == len(USERS)
    feed = news_db.list_news(limit=10)
    assert len(feed) == 1
    assert feed[0].kind == "WORLD_EVENT"
    assert feed[0].published_at == _t(33).isoformat()

    # 4) Repeated ticks after recovery are no-ops.
    again = asyncio.run(engine.tick(now=_t(34), limit=50))
    assert again["spawned_events"] == []
    assert len(_events("EventType.NEWS_BROADCASTED")) == 1
    assert len(recorder.calls) == 6
    assert len(_feed_texts()) == 1


# ---------------------------------------------------------------------------
# 7. Scenario candidates: stale claims, interrupted failure/success, single emit
# ---------------------------------------------------------------------------


def test_scenario_claim_lease_and_interrupted_alternatives_converge(room, monkeypatch):
    store, news, engine = _engine()
    recorder = _BotRecorder(store)
    monkeypatch.setattr(
        "ifrontier.services.commonbot_emergency.run_commonbot_for_earnings", recorder
    )

    # A) A stale claim with no version/outcome is released and retried once.
    stale = _scenario_card(scheduled_at=_t(-20), text="Recovered success")
    _claim_claimed(stale, age_seconds=120)
    asyncio.run(engine._tick_scenario_cards(now=_t(0), limit=20))
    assert news_db.get_scenario_state(stale)["scenario_outcome"] == "SUCCESS"
    assert _card_text(stale) == ["Recovered success"]
    assert len(_events(SCENARIO_SETTLED_EVENT)) == 1
    asyncio.run(engine._tick_scenario_cards(now=_t(1), limit=20))
    assert _card_text(stale) == ["Recovered success"]
    assert len(_events(SCENARIO_SETTLED_EVENT)) == 1

    # B) A fresh claim is treated as in-flight and NOT released (no double emit).
    fresh = _scenario_card(scheduled_at=_t(-20), text="Fresh claim")
    _claim_claimed(fresh)
    asyncio.run(engine._tick_scenario_cards(now=_t(2), limit=20))
    assert not news_db.has_variant(fresh)
    assert news_db.get_scenario_state(fresh)["scenario_outcome"] is None
    # Once stale, the same claim is released and processed.
    _claim_claimed_stale = (datetime.now(timezone.utc) - timedelta(seconds=120)).isoformat()
    conn = get_connection()
    with conn:
        conn.execute(
            "UPDATE news SET activated_at = ? WHERE card_id = ? AND variant_id IS NULL",
            (_claim_claimed_stale, fresh),
        )
    asyncio.run(engine._tick_scenario_cards(now=_t(3), limit=20))
    assert news_db.get_scenario_state(fresh)["scenario_outcome"] == "SUCCESS"
    assert _card_text(fresh) == ["Fresh claim"]

    # C) Crash after marking FAILURE but before the alternative report: the
    #    alternative is emitted and broadcast once, without success bots.
    failed_before_emit = _scenario_card(
        scheduled_at=_t(-20),
        kind="WORLD_EVENT",
        failure_outcome={"text": "Cancelled: counterparty exited."},
        text="Should never be announced",
    )
    _claim_claimed(failed_before_emit, age_seconds=120)
    news_db.mark_scenario_outcome(failed_before_emit, "FAILURE")
    before_bots = _bot_decisions()
    asyncio.run(engine._tick_scenario_cards(now=_t(4), limit=20))
    assert news_db.get_scenario_state(failed_before_emit)["scenario_outcome"] == "FAILURE"
    assert _card_text(failed_before_emit) == ["Cancelled: counterparty exited."]
    assert "Should never be announced" not in _feed_texts()
    assert _bot_decisions() == before_bots
    assert _count("SELECT COUNT(*) FROM news WHERE card_id = ? AND variant_id IS NOT NULL",
                  (failed_before_emit,)) == 1
    asyncio.run(engine._tick_scenario_cards(now=_t(5), limit=20))
    assert _card_text(failed_before_emit) == ["Cancelled: counterparty exited."]

    # D) Crash after the success version but before the outcome write: recovery
    #    marks success and publishes/bots once.
    success_midway = _scenario_card(
        scheduled_at=_t(-20), kind="WORLD_EVENT", text="Recovered public success"
    )
    _claim_claimed(success_midway, age_seconds=120)
    _vid, _ = news.emit_variant(
        card_id=success_midway, author_id="system", text="Recovered public success", now=_t(4)
    )
    before_calls = len(recorder.calls)
    asyncio.run(engine._tick_scenario_cards(now=_t(6), limit=20))
    assert news_db.get_scenario_state(success_midway)["scenario_outcome"] == "SUCCESS"
    assert _card_text(success_midway) == ["Recovered public success"]
    assert len(recorder.calls) > before_calls
    calls_after_recovery = len(recorder.calls)
    broadcast_count = len(_events("EventType.NEWS_BROADCASTED"))
    asyncio.run(engine._tick_scenario_cards(now=_t(7), limit=20))
    assert len(recorder.calls) == calls_after_recovery
    assert len(_events("EventType.NEWS_BROADCASTED")) == broadcast_count
    assert _count("SELECT COUNT(*) FROM news WHERE card_id = ? AND variant_id IS NOT NULL",
                  (success_midway,)) == 1

    # E) Crash after the alternative version but before its broadcast: recovery
    #    broadcasts once and never runs success bots.
    alt_midway = _scenario_card(
        scheduled_at=_t(-20),
        kind="WORLD_EVENT",
        failure_outcome={"text": "Alternative report only."},
        text="Alt success text that must not appear",
    )
    _claim_claimed(alt_midway, age_seconds=120)
    news_db.mark_scenario_outcome(alt_midway, "FAILURE")
    news.emit_variant(
        card_id=alt_midway, author_id="system", text="Alternative report only.", now=_t(5)
    )
    bots_before_alt = _bot_decisions()
    broadcasts_before_alt = len(_events("EventType.NEWS_BROADCASTED"))
    asyncio.run(engine._tick_scenario_cards(now=_t(8), limit=20))
    assert news_db.get_scenario_state(alt_midway)["scenario_outcome"] == "FAILURE"
    assert _card_text(alt_midway) == ["Alternative report only."]
    assert len(_events("EventType.NEWS_BROADCASTED")) == broadcasts_before_alt + 1
    assert _bot_decisions() == bots_before_alt
    asyncio.run(engine._tick_scenario_cards(now=_t(9), limit=20))
    assert len(_events("EventType.NEWS_BROADCASTED")) == broadcasts_before_alt + 1
    assert _card_text(alt_midway) == ["Alternative report only."]


def test_scenario_cards_do_not_double_emit_under_repeated_ticks_and_restart(room):
    _store, _news, engine = _engine()
    card = _scenario_card(
        scheduled_at=_t(-1),
        text="One success only",
    )
    first = asyncio.run(engine._tick_scenario_cards(now=_t(0), limit=20))
    assert first
    baseline = (
        _count("SELECT COUNT(*) FROM news WHERE card_id = ?", (card,)),
        _count("SELECT COUNT(*) FROM events WHERE event_type = ?", (SCENARIO_SETTLED_EVENT,)),
    )
    assert baseline == (2, 1)

    # Restart: drop the connection, re-init schema and run a new engine.
    room_id = room_id_var.get()
    close_connection(room_id)
    init_schema()
    _store2, _news2, engine2 = _engine()
    again = asyncio.run(engine2._tick_scenario_cards(now=_t(5), limit=20))
    assert again == []
    assert (
        _count("SELECT COUNT(*) FROM news WHERE card_id = ?", (card,)),
        _count("SELECT COUNT(*) FROM events WHERE event_type = ?", (SCENARIO_SETTLED_EVENT,)),
    ) == baseline
    assert _card_text(card) == ["One success only"]


# ---------------------------------------------------------------------------
# 8. Bot visibility: public text only, no internal facts, no title-as-fact
# ---------------------------------------------------------------------------


def test_public_bot_receives_only_public_projection_and_no_internal_evidence(room, monkeypatch):
    secret_marker = "BOT_SECRET_7ad1"
    _fact(
        "receipt:aaa:bot-boundary",
        state="DEFAULTED",
        occurred_at=_t(0),
        now=_t(1),
        reason="INTERNAL_REASON_9b2c",
        evidence={"receipt_id": "receipt:aaa:bot-boundary", "secret_marker": secret_marker},
    )
    store, news, engine = _engine()
    recorder = _BotRecorder(store)
    monkeypatch.setattr(
        "ifrontier.services.commonbot_emergency.run_commonbot_for_earnings", recorder
    )
    # Internal fact only: bots must not be invoked or see anything.
    asyncio.run(engine.tick(now=_t(30), limit=50))
    assert recorder.calls == []
    assert _bot_decisions() == 0
    assert news_db.list_inbox("bot:ret:1", limit=50) == []

    approval = _approve(
        "receipt:aaa:bot-boundary",
        disclosed_at=_t(40),
        public_reason="Public notice: missed coupon payment",
        now=_t(35),
    )
    asyncio.run(engine.tick(now=_t(40), limit=50))
    assert recorder.calls, "public disclosure should trigger bot input"
    assert _bot_decisions() == len(recorder.calls)
    for call in recorder.calls:
        # Current common-bot context carries no truth payload; if a later
        # change starts passing the approved public projection, only those
        # public fields are acceptable -- never internal facts or evidence.
        assert set(call["truth_payload"] or {}) <= {
            "disclosure_id", "symbol", "state", "reason",
            "occurred_at", "disclosed_at", "kind",
        }
        assert call["news_text"] == company_news.public_text_for_disclosure(
            {
                "disclosure_id": approval.disclosure["disclosure_id"],
                "symbol": "AAA",
                "state": "DEFAULTED",
                "reason": "Public notice: missed coupon payment",
                "occurred_at": _t(0).isoformat(),
                "disclosed_at": _t(40).isoformat(),
            }
        )
        blob = json.dumps(call, ensure_ascii=False, default=str)
        for forbidden in (
            secret_marker,
            "INTERNAL_REASON_9b2c",
            "receipt:aaa:bot-boundary",
            "issuer:AAA",
            "EVIDENCE",
        ):
            assert forbidden not in blob
    # Bots only see the public subscription copy in their own inbox.
    bot_inbox = news_db.list_inbox("bot:ret:1", limit=50)
    assert len(bot_inbox) == 1
    assert bot_inbox[0]["variant_id"] == news_db.list_news(limit=10)[0].variant_id
