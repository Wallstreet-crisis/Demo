from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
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

from ifrontier.app import room_meta
from ifrontier.domain.events.envelope import EventEnvelopeJson
from ifrontier.domain.events.types import EventType
from ifrontier.infra.sqlite import companies, db
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import get_snapshot, spend_cash
from ifrontier.infra.sqlite.schema import init_schema
from ifrontier.infra.sqlite.securities import get_security, upsert_security
from ifrontier.services import company_facts, company_news, scenario_rules
from ifrontier.services.company_facts import (
    SOURCE_CONFIRMED_WORLD_EVENT,
    SOURCE_PAYMENT_RECEIPT,
    approve_company_disclosure,
    record_company_fact,
)
from ifrontier.services.game_time import (
    pause_room_clock,
    resume_room_clock,
    set_room_clock_speed,
)
from ifrontier.services.news import NewsService
from ifrontier.services.news_tick import NewsTickEngine

NOW = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)
EPOCH = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)

PUBLIC_USERS = ("user:alice", "bot:ret:1", "user:secretary:no-access")


def _t(seconds: int) -> datetime:
    return NOW + timedelta(seconds=seconds)


@pytest.fixture
def room(tmp_path, monkeypatch):
    room_id = f"company-news-{uuid4().hex[:10]}"
    monkeypatch.setattr(db, "_get_db_path", lambda rid: tmp_path / f"{rid}.db")
    token = room_id_var.set(room_id)
    try:
        init_schema()
        _add_users(*PUBLIC_USERS)
        yield room_id
    finally:
        close_connection(room_id)
        room_id_var.reset(token)


def _add_users(*user_ids: str) -> None:
    for user_id in user_ids:
        news_db.create_user(user_id)


def _services():
    store = SqliteEventStore()
    return store, NewsService(store)


def _record_fact(
    *,
    event_id: str,
    state: str,
    source_type: str = SOURCE_PAYMENT_RECEIPT,
    symbol: str = "BLUEGOLD",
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
        evidence=evidence
        if evidence is not None
        else {"receipt_id": event_id, "paid": False},
        now=now or _t(1),
    )


def _approve(
    event_id: str,
    *,
    disclosed_at: datetime,
    public_reason: str = "Public notice: missed coupon payment",
    public_state: str | None = None,
    approved_by: str = "admin:approver-secret",
    now: datetime | None = None,
):
    return approve_company_disclosure(
        event_id=event_id,
        approved_by=approved_by,
        disclosed_at=disclosed_at,
        public_state=public_state,
        public_reason=public_reason,
        now=now or disclosed_at,
    )


def _normalized_event_types(events) -> set[str]:
    """Accept both raw ``news.x`` and ``EventType.NEWS_X`` spellings."""
    result: set[str] = set()
    for event in events:
        raw = str(getattr(event, "event_type", event))
        result.add(raw)
        for member in EventType:
            if raw in {str(member), member.value}:
                result.add(member.value)
                result.add(str(member))
                break
    return result


def _feed() -> list[dict]:
    items = []
    for row in news_db.list_news(limit=200):
        items.append(
            {
                "card_id": row.card_id,
                "variant_id": row.variant_id,
                "kind": row.kind,
                "text": row.text,
                "symbols": row.symbols,
                "tags": row.tags,
                "truth_payload": row.truth_payload,
                "author_id": row.author_id,
                "publisher_id": row.publisher_id,
                "published_at": row.published_at,
            }
        )
    return items


def _public_exposure() -> str:
    """Everything a public feed, public bot or unauthorized reader can see."""
    cards = []
    for item in _feed():
        card = news_db.get_main_card(item["card_id"])
        if card is not None:
            cards.append(
                {
                    "card_id": card.card_id,
                    "text": card.text,
                    "symbols": card.symbols,
                    "tags": card.tags,
                    "truth_payload": card.truth_payload,
                    "publisher_id": card.publisher_id,
                }
            )
    inboxes = {
        user_id: news_db.list_inbox(user_id, limit=50) for user_id in PUBLIC_USERS
    }
    return json.dumps(
        {"feed": _feed(), "cards": cards, "inboxes": inboxes},
        ensure_ascii=False,
        default=str,
    )


def _count(sql: str, params: tuple = ()) -> int:
    return int(get_connection().execute(sql, params).fetchone()[0])


def _react_with_real_ledger(store, reactions, monkeypatch, *, account_id="bot:ret:1"):
    """Test reactor that models bot reaction as a real ledger charge + event."""

    def _react(broadcast_event):
        reactions.append(str(broadcast_event.payload.get("variant_id") or ""))
        decision = EventEnvelopeJson(
            event_id=uuid4(),
            event_type=str(EventType.AI_COMMONBOT_DECISION),
            occurred_at=broadcast_event.occurred_at,
            correlation_id=broadcast_event.correlation_id,
            actor={"agent_id": "commonbot:test"},
            payload={
                "bot_id": "commonbot:test",
                "symbol": "BLUEGOLD",
                "action": "BUY",
            },
        )
        store.append(decision)
        spend_cash(
            account_id=account_id,
            amount=100.0,
            event_id=f"company-disclosure-impact:{broadcast_event.payload.get('variant_id')}",
        )
        return [decision]

    return _react


def _scenario_card(world: dict) -> SimpleNamespace:
    return SimpleNamespace(
        success_criteria={"world_v1": world},
        activation_prob=1.0,
        failure_outcome=None,
        parent_card_id=None,
    )


# --- 1. Internal facts stay internal until an approved disclosure is due -------


def test_internal_fact_is_invisible_to_feed_public_bot_and_unauthorized_secretary(room):
    event_id = "receipt:bluegold:secret-coupon"
    _record_fact(
        event_id=event_id,
        state="DEFAULTED",
        occurred_at=_t(0),
        now=_t(1),
        reason="INTERNAL_ONLY_reason_should_not_leave",
        evidence={
            "receipt_id": event_id,
            "paid": False,
            "secret_marker": "EVIDENCE_ONLY_7f3",
        },
    )

    store, news = _services()
    reactions: list[str] = []
    outcomes = company_news.publish_ready_company_disclosures(
        now=_t(300),
        news_service=news,
        event_store=store,
        reactor=lambda event: reactions.append(event.payload["variant_id"]) or [],
    )

    # No disclosure was approved: there is nothing the publisher may release.
    assert outcomes == []
    assert reactions == []
    assert news_db.list_news(limit=100) == []
    for user_id in PUBLIC_USERS:
        assert news_db.list_inbox(user_id, limit=20) == []
    assert _count("SELECT COUNT(*) FROM news") == 0
    assert _count("SELECT COUNT(*) FROM news_deliveries") == 0
    assert _count(
        "SELECT COUNT(*) FROM events WHERE event_type IN "
        "('news.broadcasted','EventType.NEWS_BROADCASTED',"
        "'ai.commonbot.decision','EventType.AI_COMMONBOT_DECISION')"
    ) == 0

    # Authorized readers can verify the internal fact; public readers cannot.
    assert companies.current_company("BLUEGOLD")["state"] == "DEFAULTED"
    assert (
        company_facts.get_company_state_at("BLUEGOLD", as_of=_t(300), audience="internal")[
            "state"
        ]
        == "DEFAULTED"
    )
    assert (
        company_facts.get_company_state_at("BLUEGOLD", as_of=_t(300), audience="public")
        is None
    )
    assert company_facts.list_public_disclosures("BLUEGOLD", as_of=_t(300)) == []
    assert [
        candidate["event_id"]
        for candidate in company_facts.list_disclosure_candidates("BLUEGOLD")
    ] == [event_id]

    exposure = _public_exposure()
    for forbidden in (
        event_id,
        "issuer:BLUEGOLD",
        "EVIDENCE_ONLY_7f3",
        "INTERNAL_ONLY_reason_should_not_leave",
        "PAYMENT_RECEIPT",
        "approved_by",
    ):
        assert forbidden not in exposure


def test_unapproved_or_not_yet_disclosed_fact_is_not_published(room):
    event_id = "world:bluegold:distress"
    _record_fact(
        event_id=event_id,
        source_type=SOURCE_CONFIRMED_WORLD_EVENT,
        state="DISTRESSED",
        occurred_at=_t(0),
        now=_t(1),
        reason="Confirmed distress",
    )
    store, news = _services()
    reactions: list[str] = []
    reactor = lambda event: reactions.append(event.payload["variant_id"]) or []  # noqa: E731

    # A fact without an approved disclosure never becomes public, even much later.
    assert company_news.publish_ready_company_disclosures(
        now=_t(1000), news_service=news, event_store=store, reactor=reactor
    ) == []
    assert news_db.list_news(limit=100) == []
    assert reactions == []

    _approve(
        event_id,
        disclosed_at=_t(120),
        public_reason="Issuer reports distress",
        now=_t(30),
    )
    # Approved, but the public entitlement time has not arrived.
    assert company_news.publish_ready_company_disclosures(
        now=_t(119), news_service=news, event_store=store, reactor=reactor
    ) == []
    assert news_db.list_news(limit=100) == []
    assert reactions == []
    assert (
        company_facts.get_company_state_at("BLUEGOLD", as_of=_t(119), audience="public")
        is None
    )

    # At the disclosed instant it is published exactly once.
    outcomes = company_news.publish_ready_company_disclosures(
        now=_t(120), news_service=news, event_store=store, reactor=reactor
    )
    assert [outcome.status for outcome in outcomes] == [company_news.STATUS_PUBLISHED]
    assert len(reactions) == 1
    assert len(_feed()) == 1
    assert (
        company_facts.get_company_state_at("BLUEGOLD", as_of=_t(120), audience="public")[
            "state"
        ]
        == "DISTRESSED"
    )


# --- 2. Approved, due disclosures create a traceable public version only ------


def test_approved_due_disclosure_publishes_only_public_projection_fields(room):
    event_id = "receipt:bluegold:coupon-2026-01"
    internal_reason = "INTERNAL_REASON_receipt_74f1"
    evidence = {
        "receipt_id": event_id,
        "obligation_id": "bond:BLUEGOLD:2026-01",
        "paid": False,
        "secret_marker": "EVIDENCE_ONLY_7f3",
    }
    _record_fact(
        event_id=event_id,
        state="DEFAULTED",
        occurred_at=_t(0),
        now=_t(1),
        reason=internal_reason,
        evidence=evidence,
    )
    approval = _approve(
        event_id,
        disclosed_at=_t(120),
        public_reason="Public notice: missed coupon payment",
        approved_by="admin:approver-secret",
        now=_t(30),
    )
    disclosure = approval.disclosure
    assert approval.idempotent is False

    store, news = _services()
    outcomes = company_news.publish_ready_company_disclosures(
        now=_t(120), news_service=news, event_store=store
    )
    assert len(outcomes) == 1
    outcome = outcomes[0]
    assert outcome.status == company_news.STATUS_PUBLISHED
    assert outcome.disclosure_id == disclosure["disclosure_id"]
    assert outcome.card_id and outcome.variant_id
    assert outcome.broadcast_event is not None
    assert outcome.public_payload == {
        "disclosure_id": disclosure["disclosure_id"],
        "symbol": "BLUEGOLD",
        "state": "DEFAULTED",
        "reason": "Public notice: missed coupon payment",
        "occurred_at": _t(0).isoformat(),
        "disclosed_at": _t(120).isoformat(),
    }

    feed = _feed()
    assert len(feed) == 1
    item = feed[0]
    assert item["card_id"] == outcome.card_id
    assert item["variant_id"] == outcome.variant_id
    assert item["kind"] == "DISCLOSURE"
    assert item["author_id"] == "system"
    # Public feed time comes from the broadcast event's logical time, not wall clock.
    assert item["published_at"] == _t(120).isoformat()
    assert item["text"] == company_news.public_text_for_disclosure(outcome.public_payload)

    card = news_db.get_main_card(outcome.card_id)
    assert card is not None
    assert card.symbols == ["BLUEGOLD"]
    assert card.publisher_id == "system"
    assert set(card.truth_payload) == {
        "disclosure_id",
        "symbol",
        "state",
        "reason",
        "occurred_at",
        "disclosed_at",
        "kind",
    }
    assert card.truth_payload["disclosure_id"] == disclosure["disclosure_id"]
    assert company_news.COMPANY_DISCLOSURE_TAG in card.tags
    assert company_news.disclosure_tag(disclosure["disclosure_id"]) in card.tags

    # Every entitled reader sees exactly one copy of the same public version.
    for user_id in PUBLIC_USERS:
        inbox = news_db.list_inbox(user_id, limit=20)
        assert [entry["variant_id"] for entry in inbox] == [outcome.variant_id]
        assert inbox[0]["text"] == item["text"]

    # Traceability: one stable correlation ID links card, variant, marker,
    # broadcast and public state reconstruction.
    corr = company_news.publication_correlation_id(disclosure["disclosure_id"])
    correlated = store.list_by_correlation_id(corr, limit=50)
    types = _normalized_event_types(correlated)
    assert {
        "news.card_created",
        "news.variant_emitted",
        "disclosure.emitted",
        "news.broadcasted",
    } <= types
    marker = next(
        event
        for event in correlated
        if "disclosure.emitted" in _normalized_event_types([event])
    )
    assert marker.payload["disclosure_id"] == disclosure["disclosure_id"]
    assert marker.payload["card_id"] == outcome.card_id
    assert marker.payload["variant_id"] == outcome.variant_id
    assert set(marker.payload) == {
        "disclosure_id",
        "symbol",
        "state",
        "reason",
        "occurred_at",
        "disclosed_at",
        "card_id",
        "variant_id",
    }
    public_state = company_facts.get_company_state_at(
        "BLUEGOLD", as_of=_t(120), audience="public"
    )
    assert public_state == {
        "audience": "public",
        "symbol": "BLUEGOLD",
        "state": "DEFAULTED",
        "disclosure_id": disclosure["disclosure_id"],
        "occurred_at": _t(0).isoformat(),
        "disclosed_at": _t(120).isoformat(),
    }

    # No internal evidence, issuer binding, source type, recording time or
    # approver may appear anywhere a public reader can see.
    exposure = _public_exposure()
    for forbidden in (
        event_id,
        "issuer:BLUEGOLD",
        "bond:BLUEGOLD:2026-01",
        "EVIDENCE_ONLY_7f3",
        internal_reason,
        "PAYMENT_RECEIPT",
        "CONFIRMED_WORLD_EVENT",
        "admin:approver-secret",
        _t(1).isoformat(),  # fact recording time
        _t(30).isoformat(),  # approval recording time
        "recorded_at",
        "approved_by",
        "company_id",
        "source_type",
        "evidence",
    ):
        assert forbidden not in exposure


# --- 3. Retry safety: one version and one economic impact per disclosure ------ #


def test_broadcast_failure_retry_reuses_version_and_reacts_once(room, monkeypatch):
    event_id = "receipt:bluegold:retry-coupon"
    _record_fact(
        event_id=event_id,
        state="DEFAULTED",
        occurred_at=_t(0),
        now=_t(1),
        reason="Missed scheduled payment",
    )
    _approve(
        event_id,
        disclosed_at=_t(120),
        public_reason="Public notice: missed coupon payment",
        now=_t(30),
    )
    store, news = _services()
    reactions: list[str] = []
    reactor = _react_with_real_ledger(store, reactions, monkeypatch)
    cash_before = float(get_snapshot("bot:ret:1").cash)

    real_broadcast = news.broadcast_variant
    attempts = {"n": 0}

    def flaky_broadcast(**kwargs):
        attempts["n"] += 1
        if attempts["n"] == 1:
            # Deliver one copy and then fail: the publication step must roll
            # the partial broadcast back so the retry cannot duplicate it.
            news.deliver_variant(
                variant_id=kwargs["variant_id"],
                to_player_id="user:alice",
                from_actor_id=kwargs.get("actor_id", "system"),
                visibility_level=kwargs.get("visibility_level", "NORMAL"),
                delivery_reason="BROADCAST",
                correlation_id=kwargs.get("correlation_id"),
                now=kwargs.get("now"),
            )
            raise RuntimeError("simulated broadcast failure")
        return real_broadcast(**kwargs)

    monkeypatch.setattr(news, "broadcast_variant", flaky_broadcast)

    first = company_news.publish_ready_company_disclosures(
        now=_t(120), news_service=news, event_store=store, reactor=reactor
    )
    assert [outcome.status for outcome in first] == [
        company_news.STATUS_BROADCAST_FAILED
    ]
    failed = first[0]
    assert failed.card_id and failed.variant_id
    assert news_db.list_news(limit=100) == []
    assert _count("SELECT COUNT(*) FROM news_deliveries") == 0
    assert _count(
        "SELECT COUNT(*) FROM events WHERE event_type IN "
        "('news.broadcasted','EventType.NEWS_BROADCASTED')"
    ) == 0
    assert reactions == []
    assert float(get_snapshot("bot:ret:1").cash) == cash_before
    # The private version exists so the retry can reuse it.
    assert _count("SELECT COUNT(*) FROM news WHERE card_id = ?", (failed.card_id,)) == 2

    # Retry: same variant, one broadcast, one public version, one reaction.
    second = company_news.publish_ready_company_disclosures(
        now=_t(120), news_service=news, event_store=store, reactor=reactor
    )
    assert [outcome.status for outcome in second] == [company_news.STATUS_PUBLISHED]
    published = second[0]
    assert (published.card_id, published.variant_id) == (
        failed.card_id,
        failed.variant_id,
    )
    assert published.reacted is True
    assert reactions == [published.variant_id]
    assert len(_feed()) == 1
    assert _count("SELECT COUNT(*) FROM news") == 2
    assert _count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == 1
    assert _count("SELECT COUNT(*) FROM news_deliveries") == len(PUBLIC_USERS)
    assert _count(
        "SELECT COUNT(*) FROM events WHERE event_type IN "
        "('news.broadcasted','EventType.NEWS_BROADCASTED')"
    ) == 1
    assert float(get_snapshot("bot:ret:1").cash) == pytest.approx(cash_before - 100.0)
    corr = company_news.publication_correlation_id(published.public_payload["disclosure_id"])
    decision_events = [
        event
        for event in store.list_by_correlation_id(corr, limit=100)
        if "AI_COMMONBOT_DECISION" in str(event.event_type)
        or "ai.commonbot.decision" in str(event.event_type)
    ]
    assert len(decision_events) == 1

    # Repeated ticks/retries are no-ops: no second version, broadcast, delivery
    # or ledger impact.
    third = company_news.publish_ready_company_disclosures(
        now=_t(180), news_service=news, event_store=store, reactor=reactor
    )
    assert [outcome.status for outcome in third] == [
        company_news.STATUS_ALREADY_PUBLISHED
    ]
    assert third[0].events == ()
    assert len(_feed()) == 1
    assert _count("SELECT COUNT(*) FROM news") == 2
    assert _count("SELECT COUNT(*) FROM news_deliveries") == len(PUBLIC_USERS)
    assert _count(
        "SELECT COUNT(*) FROM events WHERE event_type IN "
        "('news.broadcasted','EventType.NEWS_BROADCASTED')"
    ) == 1
    assert reactions == [published.variant_id]
    assert float(get_snapshot("bot:ret:1").cash) == pytest.approx(cash_before - 100.0)


# --- 4. Later state never rewrites already-public history -------------------- #


def test_later_state_and_late_fact_do_not_rewrite_earlier_public_history(room):
    first_event = "world:bluegold:distress"
    exit_event = "world:bluegold:exit"
    late_event = "world:bluegold:late-default"
    _record_fact(
        event_id=first_event,
        source_type=SOURCE_CONFIRMED_WORLD_EVENT,
        state="DISTRESSED",
        occurred_at=_t(0),
        now=_t(1),
        reason="Confirmed distress",
    )
    _record_fact(
        event_id=exit_event,
        source_type=SOURCE_CONFIRMED_WORLD_EVENT,
        state="EXITED",
        occurred_at=_t(180),
        now=_t(181),
        reason="Confirmed exit",
    )
    _approve(
        first_event,
        disclosed_at=_t(120),
        public_reason="Public notice: issuer distressed",
        now=_t(30),
    )
    _approve(
        exit_event,
        disclosed_at=_t(180),
        public_reason="Public notice: issuer exited",
        now=_t(181),
    )
    store, news = _services()

    first_out = company_news.publish_ready_company_disclosures(
        now=_t(120), news_service=news, event_store=store
    )
    assert [outcome.status for outcome in first_out] == [company_news.STATUS_PUBLISHED]
    first_card = news_db.get_main_card(first_out[0].card_id)
    first_payload_before = json.dumps(first_card.truth_payload, sort_keys=True)
    first_text_before = news_db.list_news(limit=100)[0].text

    second_out = company_news.publish_ready_company_disclosures(
        now=_t(180), news_service=news, event_store=store
    )
    second_published = [
        outcome
        for outcome in second_out
        if outcome.status == company_news.STATUS_PUBLISHED
    ]
    assert len(second_published) == 1
    assert second_published[0].public_payload["state"] == "EXITED"
    feed_after_second = _feed()
    assert len(feed_after_second) == 2
    first_row = next(
        item for item in feed_after_second if item["card_id"] == first_out[0].card_id
    )
    assert first_row["text"] == first_text_before
    first_card_after = news_db.get_main_card(first_out[0].card_id)
    assert json.dumps(first_card_after.truth_payload, sort_keys=True) == first_payload_before

    # A fact about an earlier logical time arrives late and is approved later.
    late = _record_fact(
        event_id=late_event,
        source_type=SOURCE_CONFIRMED_WORLD_EVENT,
        state="DEFAULTED",
        occurred_at=_t(90),
        now=_t(240),
        reason="Earlier default confirmed late",
    )
    assert late.outcome == companies.FACT_OUTCOME_LATE
    assert companies.current_company("BLUEGOLD")["state"] == "EXITED"
    _approve(
        late_event,
        disclosed_at=_t(240),
        public_reason="Correction: earlier default confirmed",
        now=_t(240),
    )
    third_out = company_news.publish_ready_company_disclosures(
        now=_t(240), news_service=news, event_store=store
    )
    third_published = [
        outcome
        for outcome in third_out
        if outcome.status == company_news.STATUS_PUBLISHED
    ]
    assert len(third_published) == 1
    assert third_published[0].public_payload["state"] == "DEFAULTED"

    # The earlier public history and its explanations are unchanged.
    assert [p["state"] for p in company_facts.list_public_disclosures("BLUEGOLD", as_of=_t(120))] == [
        "DISTRESSED"
    ]
    assert [p["state"] for p in company_facts.list_public_disclosures("BLUEGOLD", as_of=_t(180))] == [
        "DISTRESSED",
        "EXITED",
    ]
    assert [p["state"] for p in company_facts.list_public_disclosures("BLUEGOLD", as_of=_t(240))] == [
        "DISTRESSED",
        "EXITED",
        "DEFAULTED",
    ]
    assert company_facts.get_company_state_at("BLUEGOLD", as_of=_t(120), audience="public")[
        "state"
    ] == "DISTRESSED"
    assert company_facts.get_company_state_at("BLUEGOLD", as_of=_t(180), audience="public")[
        "state"
    ] == "EXITED"
    assert company_facts.get_company_state_at("BLUEGOLD", as_of=_t(240), audience="public")[
        "state"
    ] == "EXITED"
    assert company_facts.get_company_state_at("BLUEGOLD", as_of=_t(240), audience="internal")[
        "state"
    ] == "EXITED"

    first_card_final = news_db.get_main_card(first_out[0].card_id)
    assert json.dumps(first_card_final.truth_payload, sort_keys=True) == first_payload_before
    assert (
        next(
            row
            for row in news_db.list_news(limit=100)
            if row.card_id == first_out[0].card_id
        ).text
        == first_text_before
    )
    assert [h["state"] for h in companies.list_company_history("BLUEGOLD")] == [
        "OPERATING",
        "DISTRESSED",
        "EXITED",
    ]


# --- 5. Real state changes world eligibility; halt stays independent --------- #


def test_trusted_fact_changes_world_v1_eligibility_and_halt_only_blocks_trading(
    room,
):
    def _world(world: dict) -> scenario_rules.ScenarioDecision:
        return scenario_rules.evaluate_scenario_card(_scenario_card(world), now=_t(60))

    operating = {"company_state": {"symbol": "BLUEGOLD", "state": "OPERATING"}}
    defaulted = {"company_state": {"symbol": "BLUEGOLD", "state": "DEFAULTED"}}
    tradable = {"active_symbol": "BLUEGOLD"}
    assert _world(operating).action == "success"
    assert _world(tradable).action == "success"

    # A company-bound payment receipt is a trusted fact source.
    event_id = "receipt:bluegold:eligibility"
    result = _record_fact(
        event_id=event_id,
        state="DEFAULTED",
        occurred_at=_t(0),
        now=_t(1),
        reason="Missed scheduled payment",
    )
    assert result.applied is True
    assert companies.current_company("BLUEGOLD")["state"] == "DEFAULTED"
    assert companies.current_company("BLUEGOLD")["event_id"] == event_id

    operating_after = _world(operating)
    assert operating_after.action == "failure"
    assert operating_after.reason == "COMPANY_STATE_MISMATCH"
    assert _world(defaulted).action == "success"
    # Default alone is not a trading halt.
    assert get_security("BLUEGOLD").status == "TRADABLE"
    assert _world(tradable).action == "success"

    # Publishing an approved disclosure is a projection; it must not rewrite state.
    _approve(
        event_id,
        disclosed_at=_t(60),
        public_reason="Public notice: missed coupon payment",
        now=_t(30),
    )
    store, news = _services()
    outcomes = company_news.publish_ready_company_disclosures(
        now=_t(60), news_service=news, event_store=store
    )
    assert [outcome.status for outcome in outcomes] == [company_news.STATUS_PUBLISHED]
    assert companies.current_company("BLUEGOLD")["state"] == "DEFAULTED"
    assert [h["state"] for h in companies.list_company_history("BLUEGOLD")] == [
        "OPERATING",
        "DEFAULTED",
    ]

    # A trading halt blocks only conditions that explicitly ask for tradability.
    upsert_security(
        symbol="BLUEGOLD", sector="MILITARY", status="HALTED", seed_price=150.0
    )
    assert get_security("BLUEGOLD").status == "HALTED"
    assert companies.current_company("BLUEGOLD")["state"] == "DEFAULTED"
    assert _world(defaulted).action == "success"
    halted_trading = _world(tradable)
    assert halted_trading.action == "failure"
    assert halted_trading.reason == "ACTIVE_SYMBOL_NOT_TRADABLE"
    combined = _world(
        {
            "company_state": {"symbol": "BLUEGOLD", "state": "DEFAULTED"},
            "active_symbol": "BLUEGOLD",
        }
    )
    assert combined.action == "failure"
    assert combined.reason == "ACTIVE_SYMBOL_NOT_TRADABLE"


def test_player_default_news_text_and_llm_cannot_change_company(room):
    state_event = "receipt:bluegold:trusted-base"
    _record_fact(
        event_id=state_event,
        state="DEFAULTED",
        occurred_at=_t(0),
        now=_t(1),
        reason="Missed scheduled payment",
    )
    history_before = companies.list_company_history("BLUEGOLD")
    facts_before = companies.list_company_fact_rows("BLUEGOLD")
    state_before = companies.current_company("BLUEGOLD")["state"]

    # Player default, news text and LLM inference are not trusted evidence.
    for source_type in ("PLAYER_DEFAULT", "NEWS_TEXT", "LLM_GUESS", "RUMOUR"):
        with pytest.raises(company_facts.UntrustedCompanyFactError):
            record_company_fact(
                event_id=f"untrusted:{source_type}",
                source_type=source_type,
                company_id="issuer:BLUEGOLD",
                symbol="BLUEGOLD",
                state="EXITED",
                occurred_at=_t(30),
                reason=f"{source_type} claimed the issuer exited",
                now=_t(31),
            )
        assert companies.current_company("BLUEGOLD")["state"] == state_before
        assert companies.list_company_history("BLUEGOLD") == history_before
        assert companies.list_company_fact_rows("BLUEGOLD") == facts_before

    # Even a real public news card claiming an exit does not change the issuer.
    store, news = _services()
    card_id, _ = news.create_card(
        kind="RUMOR",
        image_anchor_id=None,
        image_uri=None,
        truth_payload={"claim": "BLUEGOLD EXITED", "direction": "DOWN"},
        symbols=["BLUEGOLD"],
        tags=["rumor"],
        actor_id="user:rumor",
        now=_t(40),
    )
    variant_id, _ = news.emit_variant(
        card_id=card_id,
        author_id="user:rumor",
        text="BLUEGOLD EXITED. The company has left the exchange.",
        now=_t(40),
    )
    news.broadcast_variant(
        variant_id=variant_id,
        channel="GLOBAL_MANDATORY",
        visibility_level="NORMAL",
        actor_id="user:rumor",
        now=_t(40),
    )
    assert len(_feed()) == 1
    assert companies.current_company("BLUEGOLD")["state"] == "DEFAULTED"
    assert companies.list_company_history("BLUEGOLD") == history_before
    assert companies.list_company_fact_rows("BLUEGOLD") == facts_before

    # world_v1 still reads the trusted state, not the news text.
    exited_card = scenario_rules.evaluate_scenario_card(
        _scenario_card({"company_state": {"symbol": "BLUEGOLD", "state": "EXITED"}}),
        now=_t(60),
    )
    assert exited_card.action == "failure"
    assert exited_card.reason == "COMPANY_STATE_MISMATCH"
    defaulted_card = scenario_rules.evaluate_scenario_card(
        _scenario_card({"company_state": {"symbol": "BLUEGOLD", "state": "DEFAULTED"}}),
        now=_t(60),
    )
    assert defaulted_card.action == "success"


# --- 6. Rollback, receipt retry and restart ---------------------------------- #


def _table_counts() -> dict[str, int]:
    return {
        "company_history": _count(
            "SELECT COUNT(*) FROM company_history WHERE symbol = 'BLUEGOLD'"
        ),
        "company_facts": _count("SELECT COUNT(*) FROM company_facts"),
        "company_disclosures": _count("SELECT COUNT(*) FROM company_disclosures"),
        "news": _count("SELECT COUNT(*) FROM news"),
        "news_deliveries": _count("SELECT COUNT(*) FROM news_deliveries"),
        "events": _count("SELECT COUNT(*) FROM events"),
        "ledger": _count("SELECT COUNT(*) FROM ledger_entries"),
    }


def test_rollback_leaves_company_history_and_public_feed_unchanged(room):
    baseline = _table_counts()
    store, news = _services()
    event_id = "receipt:bluegold:rollback-coupon"

    with pytest.raises(RuntimeError, match="abort"):
        with db.transaction():
            _record_fact(
                event_id=event_id,
                state="DEFAULTED",
                occurred_at=_t(0),
                now=_t(1),
                reason="Missed scheduled payment",
            )
            _approve(
                event_id,
                disclosed_at=_t(120),
                public_reason="Public notice: missed coupon payment",
                now=_t(30),
            )
            outcomes = company_news.publish_ready_company_disclosures(
                now=_t(120), news_service=news, event_store=store
            )
            assert [outcome.status for outcome in outcomes] == [
                company_news.STATUS_PUBLISHED
            ]
            # The writes are visible inside the transaction before it is rolled back.
            assert len(_feed()) == 1
            raise RuntimeError("abort")

    assert _table_counts() == baseline
    assert companies.current_company("BLUEGOLD")["state"] == "OPERATING"
    assert companies.list_company_fact_rows("BLUEGOLD") == []
    assert companies.list_company_disclosure_rows("BLUEGOLD") == []
    assert news_db.list_news(limit=100) == []
    assert news_db.list_inbox("bot:ret:1", limit=20) == []
    assert news_db.list_inbox("user:secretary:no-access", limit=20) == []
    assert _public_exposure() == json.dumps(
        {"feed": [], "cards": [], "inboxes": {uid: [] for uid in PUBLIC_USERS}},
        ensure_ascii=False,
    )

    # The connection remains usable after the rolled-back transaction.
    _record_fact(
        event_id=event_id,
        state="DEFAULTED",
        occurred_at=_t(0),
        now=_t(1),
        reason="Missed scheduled payment",
    )
    _approve(
        event_id,
        disclosed_at=_t(120),
        public_reason="Public notice: missed coupon payment",
        now=_t(30),
    )
    after = company_news.publish_ready_company_disclosures(
        now=_t(120), news_service=news, event_store=store
    )
    assert [outcome.status for outcome in after] == [company_news.STATUS_PUBLISHED]
    assert len(_feed()) == 1


def test_same_receipt_retry_progress_across_restart_publishes_once(room):
    event_id = "receipt:bluegold:restart-coupon"
    first = _record_fact(
        event_id=event_id,
        state="DEFAULTED",
        occurred_at=_t(0),
        now=_t(1),
        reason="Missed scheduled payment",
    )
    assert first.applied is True and first.idempotent is False
    # The same receipt retried later (new collection time) applies exactly once.
    retry = _record_fact(
        event_id=event_id,
        state="DEFAULTED",
        occurred_at=_t(0),
        now=_t(2),
        reason="Missed scheduled payment",
    )
    assert retry.applied is False and retry.idempotent is True
    assert len(companies.list_company_fact_rows("BLUEGOLD")) == 1
    assert [h["state"] for h in companies.list_company_history("BLUEGOLD")] == [
        "OPERATING",
        "DEFAULTED",
    ]

    _approve(
        event_id,
        disclosed_at=_t(120),
        public_reason="Public notice: missed coupon payment",
        now=_t(30),
    )
    store, news = _services()
    reactions: list[str] = []
    reactor = _react_with_real_ledger(store, reactions, None)
    cash_before = float(get_snapshot("bot:ret:1").cash)

    real_broadcast = news.broadcast_variant
    attempts = {"n": 0}

    def flaky_broadcast(**kwargs):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("simulated broadcast failure before restart")
        return real_broadcast(**kwargs)

    news.broadcast_variant = flaky_broadcast  # type: ignore[method-assign]
    failed = company_news.publish_ready_company_disclosures(
        now=_t(120), news_service=news, event_store=store, reactor=reactor
    )
    assert [outcome.status for outcome in failed] == [
        company_news.STATUS_BROADCAST_FAILED
    ]
    assert failed[0].card_id and failed[0].variant_id
    assert news_db.list_news(limit=100) == []
    assert reactions == []
    assert float(get_snapshot("bot:ret:1").cash) == cash_before

    # Simulate a process restart: drop the SQLite connection and rerun startup
    # schema initialization against the same on-disk room database.
    room_id = room_id_var.get()
    close_connection(room_id)
    init_schema()

    store2, news2 = _services()
    reactions2: list[str] = []
    reactor2 = _react_with_real_ledger(store2, reactions2, None)
    published = company_news.publish_ready_company_disclosures(
        now=_t(120), news_service=news2, event_store=store2, reactor=reactor2
    )
    assert [outcome.status for outcome in published] == [
        company_news.STATUS_PUBLISHED
    ]
    assert (published[0].card_id, published[0].variant_id) == (
        failed[0].card_id,
        failed[0].variant_id,
    )
    assert reactions2 == [published[0].variant_id]
    assert len(_feed()) == 1
    assert _count("SELECT COUNT(*) FROM news") == 2
    assert _count("SELECT COUNT(*) FROM news_deliveries") == len(PUBLIC_USERS)
    assert _count(
        "SELECT COUNT(*) FROM events WHERE event_type IN "
        "('news.broadcasted','EventType.NEWS_BROADCASTED')"
    ) == 1
    assert float(get_snapshot("bot:ret:1").cash) == pytest.approx(cash_before - 100.0)

    # Re-running after another restart changes nothing.
    again = company_news.publish_ready_company_disclosures(
        now=_t(180), news_service=news2, event_store=store2, reactor=reactor2
    )
    assert [outcome.status for outcome in again] == [
        company_news.STATUS_ALREADY_PUBLISHED
    ]
    close_connection(room_id)
    init_schema()
    store3, news3 = _services()
    reactions3: list[str] = []
    after_restart = company_news.publish_ready_company_disclosures(
        now=_t(240),
        news_service=news3,
        event_store=store3,
        reactor=_react_with_real_ledger(store3, reactions3, None),
    )
    assert [outcome.status for outcome in after_restart] == [
        company_news.STATUS_ALREADY_PUBLISHED
    ]
    assert reactions3 == []
    assert len(_feed()) == 1
    assert _count("SELECT COUNT(*) FROM news") == 2
    assert _count("SELECT COUNT(*) FROM news_deliveries") == len(PUBLIC_USERS)
    assert float(get_snapshot("bot:ret:1").cash) == pytest.approx(cash_before - 100.0)
    assert len(companies.list_company_fact_rows("BLUEGOLD")) == 1
    assert [h["state"] for h in companies.list_company_history("BLUEGOLD")] == [
        "OPERATING",
        "DEFAULTED",
    ]


# --- 7. The real tick entry point uses the logical clock --------------------- #


@pytest.fixture
def clock_room(tmp_path, monkeypatch):
    room_id = f"company-news-clock-{uuid4().hex[:8]}"
    monkeypatch.setattr(db, "_get_db_path", lambda rid: tmp_path / f"{rid}.db")
    meta_path = tmp_path / f"{room_id}-meta.json"
    monkeypatch.setattr(room_meta, "get_room_meta_path", lambda rid: meta_path)
    token = room_id_var.set(room_id)
    monkeypatch.setenv("IF_GAME_TIME_ENABLED", "true")
    monkeypatch.setenv("IF_GAME_EPOCH_UTC", EPOCH.isoformat())
    monkeypatch.setenv("IF_SECONDS_PER_GAME_DAY", "120")
    monkeypatch.setenv("IF_GAME_TIME_SPEED_MULTIPLIER", "1")
    monkeypatch.setenv("IF_HOLIDAY_EVERY_DAYS", "0")
    monkeypatch.setenv("IF_HOLIDAY_LENGTH_DAYS", "0")
    monkeypatch.setenv("IF_GAME_NOW_UTC", EPOCH.isoformat())
    room_meta.create_or_update_room_meta(
        room_id=room_id, player_id="user:alice", name="company news clock"
    )
    init_schema()
    _add_users(*PUBLIC_USERS)
    try:
        yield room_id
    finally:
        close_connection(room_id)
        room_id_var.reset(token)


def test_news_tick_uses_logical_clock_and_does_not_publish_early_when_paused_or_fast(
    clock_room, monkeypatch
):
    def _set_real(value: datetime) -> None:
        monkeypatch.setenv("IF_GAME_NOW_UTC", value.isoformat())

    event_id = "world:bluegold:clock-distress"
    _record_fact(
        event_id=event_id,
        source_type=SOURCE_CONFIRMED_WORLD_EVENT,
        state="DISTRESSED",
        occurred_at=EPOCH + timedelta(seconds=10),
        now=EPOCH + timedelta(seconds=11),
        reason="Confirmed distress",
    )
    _approve(
        event_id,
        disclosed_at=EPOCH + timedelta(seconds=60),
        public_reason="Public notice: issuer distressed",
        now=EPOCH + timedelta(seconds=12),
    )
    store, news = _services()
    engine = NewsTickEngine(
        store,
        news,
        small_news_interval_seconds=10**9,
        chain_interval_seconds=10**9,
    )
    # Suppress unrelated periodic spawns/chains for this deterministic tick test.
    engine._last_small_news_at = EPOCH + timedelta(days=1)
    engine._last_chain_at = EPOCH + timedelta(days=1)
    reactions: list[str] = []

    def _fake_react(*, broadcast_event, force: bool = False):
        reactions.append(str(broadcast_event.payload.get("variant_id") or ""))
        return []

    monkeypatch.setattr(engine._commonbot_emergency_runner, "maybe_react", _fake_react)

    # 1x at logical +30s: approved but not yet due; nothing may be published.
    _set_real(EPOCH + timedelta(seconds=30))
    early = asyncio.run(engine.tick(limit=50))
    assert early["now"] == (EPOCH + timedelta(seconds=30)).isoformat()
    assert early["spawned_events"] == []
    assert early["company_disclosures"] == []
    assert news_db.list_news(limit=100) == []
    assert reactions == []

    # Pause at +30s; ten real minutes pass. The frozen logical clock must not
    # advance publication to +60s.
    pause_room_clock(
        room_id=clock_room, real_now_utc=EPOCH + timedelta(seconds=30)
    )
    _set_real(EPOCH + timedelta(seconds=630))
    paused = asyncio.run(engine.tick(limit=50))
    assert paused["now"] == (EPOCH + timedelta(seconds=30)).isoformat()
    assert paused["spawned_events"] == []
    assert paused["company_disclosures"] == []
    assert news_db.list_news(limit=100) == []
    assert reactions == []

    # Resume (paused wall time excluded) and run at 4x. Five real seconds only
    # advance to +50s, still before the +60s disclosure time.
    resume_room_clock(
        room_id=clock_room, real_now_utc=EPOCH + timedelta(seconds=630)
    )
    set_room_clock_speed(
        4.0, room_id=clock_room, real_now_utc=EPOCH + timedelta(seconds=630)
    )
    _set_real(EPOCH + timedelta(seconds=635))
    fast_early = asyncio.run(engine.tick(limit=50))
    assert fast_early["now"] == (EPOCH + timedelta(seconds=50)).isoformat()
    assert fast_early["spawned_events"] == []
    assert fast_early["company_disclosures"] == []
    assert news_db.list_news(limit=100) == []
    assert reactions == []

    # Eight real seconds at 4x reach logical +62s: now the disclosure is due and
    # is published at the logical tick time, not the wall-clock time.
    _set_real(EPOCH + timedelta(seconds=638))
    due = asyncio.run(engine.tick(limit=50))
    assert due["now"] == (EPOCH + timedelta(seconds=62)).isoformat()
    assert [entry["status"] for entry in due["company_disclosures"]] == [
        company_news.STATUS_PUBLISHED
    ]
    card_id = due["company_disclosures"][0]["card_id"]
    variant_id = due["company_disclosures"][0]["variant_id"]
    assert card_id and variant_id
    feed = _feed()
    assert len(feed) == 1
    assert feed[0]["published_at"] == (EPOCH + timedelta(seconds=62)).isoformat()
    assert feed[0]["card_id"] == card_id
    assert reactions == [variant_id]
    stored_card = news_db.get_main_card(card_id)
    assert stored_card.published_at == (EPOCH + timedelta(seconds=62)).isoformat()
    assert (
        company_facts.get_company_state_at(
            "BLUEGOLD",
            as_of=EPOCH + timedelta(seconds=62),
            audience="public",
        )["state"]
        == "DISTRESSED"
    )

    # Another tick at the same frozen instant (still 4x) only reports the
    # already-published state: no second version or reaction.
    again = asyncio.run(engine.tick(limit=50))
    assert again["now"] == (EPOCH + timedelta(seconds=62)).isoformat()
    assert again["company_disclosures"] == []
    assert again["spawned_events"] == []
    assert len(_feed()) == 1
    assert _count("SELECT COUNT(*) FROM news") == 2
    assert reactions == [variant_id]


def test_tick_default_commonbot_runner_reacts_once_after_public_disclosure(
    room, monkeypatch
):
    """The production tick path wires the real emergency runner exactly once."""
    event_id = "receipt:bluegold:commonbot-reaction"
    _record_fact(
        event_id=event_id,
        state="DEFAULTED",
        occurred_at=_t(0),
        now=_t(1),
        reason="Missed scheduled payment",
    )
    approval = _approve(
        event_id,
        disclosed_at=_t(120),
        public_reason="Public notice: missed coupon payment",
        now=_t(30),
    )
    store, news = _services()
    engine = NewsTickEngine(
        store,
        news,
        small_news_interval_seconds=10**9,
        chain_interval_seconds=10**9,
    )
    engine._last_small_news_at = _t(10**7)
    engine._last_chain_at = _t(10**7)
    called: list[str] = []

    def _decision_stub(**kwargs):
        called.append(str(kwargs.get("bot_id") or ""))
        decision = EventEnvelopeJson(
            event_id=uuid4(),
            event_type=str(EventType.AI_COMMONBOT_DECISION),
            occurred_at=_t(120),
            correlation_id=kwargs.get("correlation_id"),
            actor={"agent_id": kwargs.get("bot_id")},
            payload={
                "bot_id": kwargs.get("bot_id"),
                "symbol": kwargs.get("symbol"),
                "action": "HOLD",
            },
        )
        # No trade intent: this test isolates the reaction wiring from matching.
        return decision, None

    monkeypatch.setattr(
        "ifrontier.services.commonbot_emergency.run_commonbot_for_earnings",
        _decision_stub,
    )

    first = asyncio.run(engine.tick(now=_t(120), limit=50))
    assert first["now"] == _t(120).isoformat()
    assert [entry["status"] for entry in first["company_disclosures"]] == [
        company_news.STATUS_PUBLISHED
    ]
    published = first["company_disclosures"][0]
    assert published["reacted"] is True
    assert len(called) == 6  # the six default common-bot cohorts
    corr = company_news.publication_correlation_id(
        approval.disclosure["disclosure_id"]
    )
    first_reactions = [
        event
        for event in store.list_by_correlation_id(corr, limit=200)
        if "AI_COMMONBOT_DECISION" in str(event.event_type)
        or "ai.commonbot.decision" in str(event.event_type)
    ]
    assert len(first_reactions) == 6
    assert len(_feed()) == 1

    # A repeated tick sees the recorded reaction and must not run bots again.
    second = asyncio.run(engine.tick(now=_t(130), limit=50))
    assert second["company_disclosures"] == []
    assert len(called) == 6
    assert len(_feed()) == 1
    assert _count("SELECT COUNT(*) FROM news") == 2
