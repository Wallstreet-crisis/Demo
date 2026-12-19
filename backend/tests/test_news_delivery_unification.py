"""Unified delivery semantics for the legacy /news routes.

Covers the task-6 bridge landed in ``services/news_delivery_legacy.py``:

* paid promotion and social propagation record actual PAID_PROMOTION /
  SOCIAL_PROPAGATION deliveries, unified receipts (produced/delivered/effective
  timestamps, channel, source, is_new) and an observational
  ``legacy:promote:*`` plan/step (NULL owner, synthetic target);
* a paid promotion charges the real ledger only for deliveries actually
  written, charges once on replay, and records a partial step when one target
  fails;
* private promotion observer views expose only the caller's own receipt,
  never other recipients, hidden truth or parent text;
* broadcast records ``legacy:broadcast:*`` published step timings and drives
  the bot reaction through the shared once-only marker/correlation gate
  (same key / same correlation replay -> no second fire; fresh correlation ->
  the reactor runs once again);
* the shared service entry used by /news/propagate is directly callable by
  production callers (for example market-bots) with actor ids, no token.
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest


@pytest.fixture(autouse=True)
def _legacy_news_timing(monkeypatch):
    from news_time_legacy import pin_legacy

    pin_legacy(monkeypatch)
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.app import api, room_engine
from ifrontier.app.main import app
from ifrontier.app.room_meta import RoomGameSettings, create_or_update_room_meta
from ifrontier.infra.sqlite import db, news as news_db, schema
from ifrontier.infra.sqlite.db import close_connection, get_connection
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from ifrontier.services import news_delivery
from ifrontier.services import news_delivery_legacy as legacy
from ifrontier.services.news import NewsService
from ifrontier.services.news_delivery_spec import legacy_delivery_suppressed
from ifrontier.services.news_tick_recovery import _delivery_plan_controls

ALICE = "user:uni:alice"
BOB = "user:uni:bob"
CAROL = "user:uni:carol"
MALLORY = "user:uni:mallory"
BOT = "bot:ret:1"
ADMIN_TOKEN = "delivery-uni-admin-token"

DELIVERED_EVENTS = ("news.delivered", "EventType.NEWS_DELIVERED")
BROADCAST_EVENTS = ("news.broadcasted", "EventType.NEWS_BROADCASTED")
STEP_EVENT = ("news.delivery.step", "EventType.NEWS_DELIVERY_STEP")
REACTION_EVENT = ("news.delivery.reacted", "EventType.NEWS_DELIVERY_REACTED")


# ---------------------------------------------------------------------------
# Fixture / helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def env(tmp_path, monkeypatch):
    room = f"news-uni-{uuid4().hex[:10]}"
    monkeypatch.setattr(db, "_get_db_path", lambda rid: tmp_path / f"{rid}.db")
    monkeypatch.setattr(room_engine.room_manager, "is_room_active", lambda rid: True)
    monkeypatch.setattr(room_engine.room_manager, "get_room_engine", lambda rid: None)
    monkeypatch.setenv("IF_ROOM_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("IF_GLOBAL_STUDIO_DB", str(tmp_path / "global_studio.db"))
    monkeypatch.setenv("IF_AUTH_REQUIRED", "1")
    monkeypatch.setenv("IF_AUTH_SECRET", f"news-uni-secret-{uuid4().hex}")
    monkeypatch.setenv("IF_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.delenv("IF_AUTH_TTL_SECONDS", raising=False)
    monkeypatch.setenv("IF_NEWS_PROPAGATE_CASH_PER_DELIVERY", "1.0")
    monkeypatch.setenv("IF_NEWS_PROPAGATE_MUTATION_MULT", "0.0")
    # Never let a test start a real LLM/bot order unless the test opts in.
    monkeypatch.setattr(api._commonbot_emergency_runner, "maybe_react", lambda **kw: [])
    monkeypatch.setattr(api._commonbot_emergency_runner, "react_to_delivery", lambda **kw: [])

    token = db.room_id_var.set(room)
    schema.init_schema()
    for actor, cash in (
        (ALICE, 10_000.0),
        (BOB, 10_000.0),
        (CAROL, 10_000.0),
        (MALLORY, 10_000.0),
        (BOT, 10_000.0),
    ):
        create_account(actor, owner_type="user", initial_cash=cash)
        news_db.create_user(actor)
    create_or_update_room_meta(
        room,
        "host",
        name="unified delivery test room",
        game_settings=RoomGameSettings(news_store_items=[]),
    )

    client = TestClient(app)
    base_headers = {"X-Room-Id": room}
    tokens: dict[str, str] = {}

    def auth(actor: str, *, key: str | None = None) -> dict[str, str]:
        if actor not in tokens:
            resp = client.post(
                "/auth/claim", json={"actor_id": actor}, headers=base_headers
            )
            assert resp.status_code == 200, resp.text
            tokens[actor] = resp.json()["token"]
        headers = {**base_headers, "X-Player-Token": tokens[actor]}
        if key is not None:
            headers["Idempotency-Key"] = key
        return headers

    def count(sql: str, params: tuple = ()) -> int:
        row = get_connection().execute(sql, params).fetchone()
        return int(row[0]) if row is not None else 0

    def event_count(types: tuple[str, ...], where: str = "", params: tuple = ()) -> int:
        marks = ",".join("?" for _ in types)
        sql = f"SELECT COUNT(*) FROM events WHERE event_type IN ({marks})"
        args: list[object] = list(types)
        if where:
            sql += f" AND {where}"
            args.extend(params)
        return count(sql, tuple(args))

    def seed_card(
        *,
        publisher: str = ALICE,
        text: str = "root text for unified delivery",
        truth_marker: str | None = None,
    ) -> tuple[str, str]:
        svc = NewsService(SqliteEventStore())
        truth = truth_marker or f"HIDDEN-TRUTH-{uuid4().hex[:10]}"
        card_id, _ = svc.create_card(
            kind="RUMOR",
            image_anchor_id=None,
            image_uri=None,
            truth_payload={"direction": "UP", "secret_truth": truth},
            symbols=["BLUEGOLD"],
            tags=[],
            actor_id=publisher,
        )
        variant_id, _ = svc.emit_variant(card_id=card_id, author_id=publisher, text=text)
        svc.grant_ownership(card_id=card_id, to_user_id=publisher, granter_id="system")
        return card_id, variant_id

    try:
        yield SimpleNamespace(
            client=client,
            room=room,
            headers=base_headers,
            auth=auth,
            tokens=tokens,
            count=count,
            event_count=event_count,
            seed_card=seed_card,
            db=news_db,
            tmp_path=tmp_path,
        )
    finally:
        close_connection(room)
        db.room_id_var.reset(token)


def _post(env, path: str, body: dict, *, actor: str, key: str | None = None):
    headers = env.auth(actor, key=key)
    if path == "/news/broadcast":  # exercise the operator delivery bridge
        headers["X-Admin-Token"] = ADMIN_TOKEN
    return env.client.post(path, json=body, headers=headers)


def _promotion_receipts(plan_id: str) -> list[dict]:
    return [
        dict(r)
        for r in get_connection()
        .execute(
            "SELECT * FROM news_delivery_receipts WHERE plan_id = ? ORDER BY rowid ASC",
            (plan_id,),
        )
        .fetchall()
    ]


def _plan_steps(plan_id: str) -> list[dict]:
    return [
        dict(r)
        for r in get_connection()
        .execute(
            "SELECT * FROM news_delivery_steps WHERE plan_id = ? ORDER BY rowid ASC",
            (plan_id,),
        )
        .fetchall()
    ]


def _plan_row(plan_id: str) -> dict | None:
    row = get_connection().execute(
        "SELECT * FROM news_delivery_plans WHERE plan_id = ?", (plan_id,)
    ).fetchone()
    return dict(row) if row is not None else None


# ---------------------------------------------------------------------------
# 1. Paid promotion: unified receipts / plan / charge / observer scoping
# ---------------------------------------------------------------------------


def test_paid_promotion_writes_unified_receipts_plan_and_charges_written_deliveries(
    env, monkeypatch
) -> None:
    secret_truth = "HIDDEN-TRUTH-UNIFIED-SECRET"
    card_id, variant_id = env.seed_card(
        text="ROOT-PARENT-TEXT-UNIFIED", truth_marker=secret_truth
    )

    # Followers: BOB (human) + BOT (bot cohort); CAROL is not a follower.
    env.db.follow(follower_id=BOB, followee_id=ALICE)
    env.db.follow(follower_id=BOT, followee_id=ALICE)

    reacted: list[str] = []

    def _record_react(*, delivery_event, force: bool = False):
        reacted.append(str(delivery_event.payload.get("to_player_id")))
        return []

    monkeypatch.setattr(api._commonbot_emergency_runner, "react_to_delivery", _record_react)

    key = f"promote-{uuid4()}"
    body = {
        "variant_id": variant_id,
        "from_actor_id": ALICE,
        "visibility_level": "NORMAL",
        "spend_cash": 2.0,
        "limit": 2,
    }
    resp = _post(env, "/news/propagate", body, actor=ALICE, key=key)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["delivered"] == 2  # BOB + BOT

    # Real ledger: charged only for the two actually written deliveries.
    snap = get_snapshot(ALICE)
    assert float(snap.cash) == pytest.approx(10_000.0 - 2.0)
    assert env.event_count(DELIVERED_EVENTS) == 2
    assert env.count(
        "SELECT COUNT(*) FROM news_deliveries WHERE delivery_reason = ?", ("PAID_PROMOTION",)
    ) == 2

    # Receipts: one per delivered recipient, unified fields + timings.
    receipt_rows = get_connection().execute(
        "SELECT * FROM news_delivery_receipts ORDER BY rowid ASC"
    ).fetchall()
    assert len(receipt_rows) == 2
    receipts = [dict(r) for r in receipt_rows]
    plan_ids = {r["plan_id"] for r in receipts}
    assert len(plan_ids) == 1
    plan_id = next(iter(plan_ids))
    assert plan_id.startswith("legacy:promote:")
    assert {r["user_id"] for r in receipts} == {BOB, BOT}
    for r in receipts:
        assert r["step_id"] == "promote"
        assert r["channel"] == "promotion"
        assert r["delivery_reason"] == "PAID_PROMOTION"
        assert r["visibility_level"] == "NORMAL"
        assert r["selection_source"] == "followers_of"
        assert int(r["is_new"]) == 1
        assert r["produced_at"] and r["delivered_at"] and r["effective_at"]
        assert datetime.fromisoformat(r["produced_at"]) <= datetime.fromisoformat(
            r["delivered_at"]
        ) <= datetime.fromisoformat(r["effective_at"])

    # Plan/step is observationally legacy, never an authored scenario step.
    plan_row = _plan_row(plan_id)
    assert plan_row is not None
    assert plan_row["owner_card_id"] is None
    assert plan_row["status"] == "COMPLETED"
    assert '"legacy":true' in plan_row["plan_json"]
    steps = _plan_steps(plan_id)
    assert len(steps) == 1
    step = steps[0]
    assert step["target_card_id"] == f"legacy:variant:{variant_id}"
    assert step["status"] == "DELIVERED"
    assert step["delivered_count"] == 2
    assert step["shortfall"] == 0
    assert step["published_at"] is None
    assert step["variant_id"] == variant_id
    assert plan_row["t0"] == step["delivered_at"]
    assert env.event_count(STEP_EVENT) == 1
    assert legacy_delivery_suppressed(card_id) is False
    assert legacy_delivery_suppressed(card_id, "failure") is False
    assert _delivery_plan_controls(card_id, "success") is False
    assert _delivery_plan_controls(card_id, "failure") is False

    # The tick never advances/duplicates a legacy record, even if named.
    summary = news_delivery.advance_deliveries(
        now=datetime.now(timezone.utc), plan_ids=[plan_id], register_embedded=False
    )
    assert summary["plans"] == []
    assert summary["events"] == []
    assert env.count("SELECT COUNT(*) FROM news_delivery_receipts") == 2
    assert env.event_count(STEP_EVENT) == 1
    assert env.event_count(REACTION_EVENT) == 1

    # Only the bot/cohort target triggers a reaction; the human does not.
    assert reacted == [BOT]
    markers = get_connection().execute(
        "SELECT * FROM events WHERE event_type IN (?, ?)", REACTION_EVENT
    ).fetchall()
    assert len(markers) == 1
    assert str(dict(markers[0])["payload_json"]).find(BOT) >= 0

    # Observer views: each player sees only their own receipt; CAROL sees none.
    bob_plan = env.client.get(
        f"/world/delivery/plans/{plan_id}", headers=env.auth(BOB)
    )
    assert bob_plan.status_code == 200, bob_plan.text
    bob_view = bob_plan.json()
    assert bob_view["view"] == "observer"
    assert len(bob_view["steps"]) == 1
    bob_step = bob_view["steps"][0]
    # Observer own_receipts never carry user_id (the observer is implicit) and
    # contain only the caller's own receipt.
    assert len(bob_step["own_receipts"]) == 1
    assert bob_step["own_receipts"][0]["variant_id"] == variant_id
    assert bob_step["own_receipts"][0]["delivery_id"]
    assert BOT not in bob_plan.text
    assert CAROL not in bob_plan.text
    assert "selected" not in bob_plan.text and "shortfall" not in bob_plan.text

    carol_plan = env.client.get(
        f"/world/delivery/plans/{plan_id}", headers=env.auth(CAROL)
    )
    assert carol_plan.status_code == 200, carol_plan.text
    assert carol_plan.json()["steps"] == []
    assert variant_id not in carol_plan.text
    assert BOT not in carol_plan.text and BOB not in carol_plan.text

    bob_receipts = env.client.get("/world/delivery/receipts", headers=env.auth(BOB))
    assert bob_receipts.status_code == 200, bob_receipts.text
    bob_items = bob_receipts.json()["items"]
    assert len(bob_items) == 1
    assert bob_items[0]["plan_id"] == plan_id
    assert bob_items[0]["step_id"] == "promote"
    assert bob_items[0]["channel"] == "promotion"
    assert bob_items[0]["delivery_reason"] == "PAID_PROMOTION"
    assert bob_items[0]["variant_id"] == variant_id
    assert BOT not in bob_receipts.text
    carol_receipts = env.client.get("/world/delivery/receipts", headers=env.auth(CAROL))
    assert carol_receipts.json()["items"] == []

    # Access follows the real receipt: BOB may read; CAROL may not.
    bob_access = env.client.get(
        f"/world/delivery/variants/{variant_id}/access", headers=env.auth(BOB)
    )
    assert bob_access.json()["allowed"] is True
    carol_access = env.client.get(
        f"/world/delivery/variants/{variant_id}/access", headers=env.auth(CAROL)
    )
    assert carol_access.json()["allowed"] is False
    mallory_access = env.client.get(
        f"/world/delivery/variants/{variant_id}/access", headers=env.auth(MALLORY)
    )
    assert mallory_access.json()["allowed"] is False

    # No hidden truth / parent text leaks through the legacy response or views.
    assert secret_truth not in resp.text
    assert secret_truth not in (bob_plan.text + bob_receipts.text + carol_plan.text)
    assert "ROOT-PARENT-TEXT-UNIFIED" not in bob_receipts.text

    # Host-only timeline keeps the full selected pool, but still no truth/text.
    host_view = news_delivery.get_plan_timeline(plan_id)
    assert host_view["view"] == "host"
    selected = host_view["steps"][0]["decision"]["selected"]
    assert {s["user_id"] for s in selected} == {BOB, BOT}
    assert secret_truth not in str(host_view)
    assert "ROOT-PARENT-TEXT-UNIFIED" not in str(host_view)


# ---------------------------------------------------------------------------
# 2. Partial failure: charge only actual deliveries, step records shortfall
# ---------------------------------------------------------------------------


def test_promotion_partial_delivery_failure_charges_only_actual_deliveries(
    env, monkeypatch
) -> None:
    _, variant_id = env.seed_card(text="partial delivery root")
    env.db.follow(follower_id=BOB, followee_id=ALICE)
    env.db.follow(follower_id=CAROL, followee_id=ALICE)
    real_deliver = NewsService.deliver_variant

    def _flaky_deliver(self, *, variant_id, to_player_id, **kwargs):
        if to_player_id == CAROL:
            raise ValueError("simulated recipient delivery failure")
        return real_deliver(self, variant_id=variant_id, to_player_id=to_player_id, **kwargs)

    monkeypatch.setattr(NewsService, "deliver_variant", _flaky_deliver)

    resp = _post(
        env,
        "/news/propagate",
        {
            "variant_id": variant_id,
            "from_actor_id": ALICE,
            "visibility_level": "NORMAL",
            "spend_cash": 5.0,
            "limit": 2,
        },
        actor=ALICE,
        key=f"partial-{uuid4()}",
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["delivered"] == 1  # only BOB would be charged

    assert float(get_snapshot(ALICE).cash) == pytest.approx(10_000.0 - 1.0)
    assert env.count(
        "SELECT COUNT(*) FROM news_deliveries WHERE delivery_reason = ?", ("PAID_PROMOTION",)
    ) == 1
    receipts = [
        dict(r)
        for r in get_connection()
        .execute("SELECT * FROM news_delivery_receipts ORDER BY rowid ASC")
        .fetchall()
    ]
    assert [r["user_id"] for r in receipts] == [BOB]
    plan_id = receipts[0]["plan_id"]
    steps = _plan_steps(plan_id)
    assert len(steps) == 1
    assert steps[0]["status"] == "PARTIAL"
    assert steps[0]["delivered_count"] == 1
    assert steps[0]["shortfall"] == 1
    assert steps[0]["reason"] == "DELIVERY_FAILED"
    assert _plan_row(plan_id)["status"] == "PARTIAL"


# ---------------------------------------------------------------------------
# 3. Replay / fresh exposure / social propagation marker semantics
# ---------------------------------------------------------------------------


def test_promotion_replay_and_repeated_exposure_markers(env, monkeypatch) -> None:
    _, variant_id = env.seed_card(text="repeat exposure root")
    env.db.follow(follower_id=BOB, followee_id=ALICE)
    env.db.follow(follower_id=BOT, followee_id=ALICE)
    reacted: list[str] = []

    def _record_react(*, delivery_event, force: bool = False):
        reacted.append(str(delivery_event.payload.get("to_player_id")))
        return []

    monkeypatch.setattr(api._commonbot_emergency_runner, "react_to_delivery", _record_react)

    paid_body = {
        "variant_id": variant_id,
        "from_actor_id": ALICE,
        "visibility_level": "NORMAL",
        "spend_cash": 2.0,
        "limit": 2,
    }
    key1 = f"repeat-1-{uuid4()}"
    first = _post(env, "/news/propagate", paid_body, actor=ALICE, key=key1)
    assert first.status_code == 200, first.text
    first_data = first.json()
    assert first_data["delivered"] == 2
    assert reacted == [BOT]
    assert env.event_count(REACTION_EVENT) == 1
    assert float(get_snapshot(ALICE).cash) == pytest.approx(10_000.0 - 2.0)

    # Same request key: cached first result, no new charge/delivery/reaction.
    replay = _post(env, "/news/propagate", paid_body, actor=ALICE, key=key1)
    assert replay.status_code == 200, replay.text
    assert replay.headers.get("Idempotent-Replayed") == "true"
    assert replay.json() == first_data
    assert reacted == [BOT]
    assert env.event_count(REACTION_EVENT) == 1
    assert env.count("SELECT COUNT(*) FROM news_delivery_receipts") == 2
    assert env.count("SELECT COUNT(*) FROM news_delivery_plans") == 1
    assert float(get_snapshot(ALICE).cash) == pytest.approx(10_000.0 - 2.0)

    # A fresh key is a fresh exposure: new PAID_PROMOTION delivery/receipt for
    # the same variant, charged and reacted again (attention can be affected
    # repeatedly; once-only guidance is guarded inside the reactor/issuance).
    key2 = f"repeat-2-{uuid4()}"
    second = _post(env, "/news/propagate", paid_body, actor=ALICE, key=key2)
    assert second.status_code == 200, second.text
    assert second.json()["delivered"] == 2
    assert reacted == [BOT, BOT]
    assert env.event_count(REACTION_EVENT) == 2
    assert env.count("SELECT COUNT(*) FROM news_delivery_receipts") == 4
    assert env.count("SELECT COUNT(*) FROM news_delivery_plans") == 2
    assert float(get_snapshot(ALICE).cash) == pytest.approx(10_000.0 - 4.0)
    plans = [
        dict(r)
        for r in get_connection()
        .execute("SELECT plan_id, rowid FROM news_delivery_plans ORDER BY rowid ASC")
        .fetchall()
    ]
    assert len({p["plan_id"] for p in plans}) == 2
    # Each exposure has exactly one marker whose payload names its plan.
    markers = [
        dict(r)
        for r in get_connection()
        .execute("SELECT payload_json FROM events WHERE event_type IN (?, ?)", REACTION_EVENT)
        .fetchall()
    ]
    for plan in plans:
        hits = [m for m in markers if plan["plan_id"] in str(m["payload_json"])]
        assert len(hits) == 1

    # Social propagation is free and non-repeatable: first writes, second
    # returns delivered=0, records a receipt with is_new=0 and does not react
    # again for the already-existing delivery.
    social_body = {
        "variant_id": variant_id,
        "from_actor_id": ALICE,
        "visibility_level": "PRIVATE",
        "limit": 2,
    }
    reacted_before = len(reacted)
    social_first = _post(env, "/news/propagate", social_body, actor=ALICE, key=f"social-1-{uuid4()}")
    assert social_first.status_code == 200, social_first.text
    assert social_first.json()["delivered"] == 2
    # delivery rows for SOCIAL_PROPAGATION: BOB and BOT are new recipients for
    # this reason (previously only PAID_PROMOTION existed).
    social_deliveries = env.count(
        "SELECT COUNT(*) FROM news_deliveries WHERE delivery_reason = ?",
        ("SOCIAL_PROPAGATION",),
    )
    assert social_deliveries == 2
    social_plan = get_connection().execute(
        "SELECT plan_id FROM news_delivery_receipts WHERE delivery_reason = ? "
        "ORDER BY rowid DESC LIMIT 1",
        ("SOCIAL_PROPAGATION",),
    ).fetchone()["plan_id"]
    social_receipts = _promotion_receipts(social_plan)
    assert all(r["channel"] == "private" for r in social_receipts)
    assert all(r["delivery_reason"] == "SOCIAL_PROPAGATION" for r in social_receipts)
    assert all(int(r["is_new"]) == 1 for r in social_receipts)
    # Only the bot target reacts (once); the human target does not.
    assert len(reacted) == reacted_before + 1
    assert reacted[-1] == BOT

    reacted_before_second = len(reacted)
    social_second = _post(
        env, "/news/propagate", social_body, actor=ALICE, key=f"social-2-{uuid4()}"
    )
    assert social_second.status_code == 200, social_second.text
    assert social_second.json()["delivered"] == 0
    second_plan = get_connection().execute(
        "SELECT plan_id FROM news_delivery_receipts ORDER BY rowid DESC LIMIT 1"
    ).fetchone()["plan_id"]
    second_receipts = _promotion_receipts(second_plan)
    assert len(second_receipts) == 2
    assert all(int(r["is_new"]) == 0 for r in second_receipts)
    # No new delivery row, no charge, no second reaction for this exposure.
    assert env.count(
        "SELECT COUNT(*) FROM news_deliveries WHERE delivery_reason = ?",
        ("SOCIAL_PROPAGATION",),
    ) == 2
    assert len(reacted) == reacted_before_second
    assert float(get_snapshot(ALICE).cash) == pytest.approx(10_000.0 - 4.0)


# ---------------------------------------------------------------------------
# 4. Direct service entry for other production callers (market-bots)
# ---------------------------------------------------------------------------


def test_paid_promote_variant_service_entry_for_direct_callers(env, monkeypatch) -> None:
    _, variant_id = env.seed_card(text="direct service entry root", truth_marker="HIDDEN-DIRECT")
    env.db.follow(follower_id=BOB, followee_id=ALICE)
    env.db.follow(follower_id=BOT, followee_id=ALICE)
    reacted: list[str] = []

    def _record_react(*, delivery_event, force: bool = False):
        reacted.append(str(delivery_event.payload.get("to_player_id")))
        return []

    service = NewsService(SqliteEventStore())
    key = f"direct-{uuid4()}"
    outcome = legacy.paid_promote_variant(
        service,
        variant_id=variant_id,
        from_actor_id=ALICE,
        limit=2,
        spend_cash=2.0,
        visibility_level="NORMAL",
        request_key=key,
        reactor=_record_react,
    )
    assert outcome["delivered"] == 2
    assert len(outcome["events"]) == 2
    assert outcome["plan_id"].startswith("legacy:promote:")
    assert outcome["step_id"] == "promote"
    assert outcome["charge_cash"] == pytest.approx(2.0)
    assert outcome["per_delivery_cost"] == pytest.approx(1.0)
    assert outcome["replayed"] is False
    assert {s["user_id"] for s in outcome["selected"]} == {BOB, BOT}
    assert len(outcome["receipts"]) == 2
    assert reacted == [BOT]
    assert float(get_snapshot(ALICE).cash) == pytest.approx(10_000.0 - 2.0)

    # Replaying the same request key from the service entry does not bill or
    # deliver again and converges on the existing exposure marker.
    replay = legacy.paid_promote_variant(
        service,
        variant_id=variant_id,
        from_actor_id=ALICE,
        limit=2,
        spend_cash=2.0,
        visibility_level="NORMAL",
        request_key=key,
        reactor=_record_react,
    )
    assert replay["replayed"] is True
    assert replay["delivered"] == 2
    assert reacted == [BOT]
    assert env.count("SELECT COUNT(*) FROM news_delivery_receipts") == 2
    assert float(get_snapshot(ALICE).cash) == pytest.approx(10_000.0 - 2.0)

    # Service-level guards: non-positive budget and unreadable sender fail
    # before any delivery/charge.
    with pytest.raises(ValueError):
        legacy.paid_promote_variant(
            service, variant_id=variant_id, from_actor_id=ALICE, limit=2, spend_cash=0.0
        )
    with pytest.raises(ValueError):
        legacy.paid_promote_variant(
            service, variant_id=variant_id, from_actor_id=MALLORY, limit=2, spend_cash=2.0
        )
    assert env.count("SELECT COUNT(*) FROM news_delivery_receipts") == 2
    assert float(get_snapshot(ALICE).cash) == pytest.approx(10_000.0 - 2.0)


# ---------------------------------------------------------------------------
# 5. Broadcast: legacy plan timings + once-only reaction markers
# ---------------------------------------------------------------------------


def test_legacy_broadcast_plan_timings_and_once_only_reaction_markers(
    env, monkeypatch
) -> None:
    card_id, variant_id = env.seed_card(
        text="BROADCAST-PARENT-TEXT-UNIFIED", truth_marker="HIDDEN-BROADCAST-TRUTH"
    )
    calls: list[str] = []

    def _record_react(*, broadcast_event, force: bool = False):
        calls.append(str(broadcast_event.event_id))
        return []

    monkeypatch.setattr(api._commonbot_emergency_runner, "maybe_react", _record_react)

    corr1 = str(uuid4())
    key1 = f"bc-1-{uuid4()}"
    body = {
        "variant_id": variant_id,
        "actor_id": ALICE,
        "channel": "GLOBAL_MANDATORY",
        "visibility_level": "NORMAL",
        "limit_users": 100,
        "correlation_id": corr1,
    }
    first = _post(env, "/news/broadcast", body, actor=ALICE, key=key1)
    assert first.status_code == 200, first.text
    first_data = first.json()
    assert first_data["delivered"] == 5  # ALICE, BOB, CAROL, MALLORY, BOT
    assert calls == [first_data["event_id"]]
    plan_id = legacy.legacy_broadcast_plan_id(corr1)
    assert plan_id == f"legacy:broadcast:{corr1}"
    plan_row = _plan_row(plan_id)
    assert plan_row is not None
    assert plan_row["owner_card_id"] is None
    assert plan_row["status"] == "COMPLETED"
    assert '"legacy":true' in plan_row["plan_json"]
    steps = _plan_steps(plan_id)
    assert len(steps) == 1
    step = steps[0]
    assert step["step_id"] == "broadcast"
    assert step["channel"] == "broadcast"
    assert step["target_card_id"] == f"legacy:variant:{variant_id}"
    assert step["status"] == "DELIVERED"
    assert step["delivered_count"] == 5
    assert step["published_at"] is not None
    assert step["delivered_at"] == step["published_at"] == step["effective_at"]
    assert step["produced_at"] is not None
    assert datetime.fromisoformat(step["produced_at"]) <= datetime.fromisoformat(
        step["published_at"]
    )
    decision = __import__("json").loads(step["decision_json"])
    assert decision["legacy"] is True
    assert decision["endpoint"] == "POST /news/broadcast"
    assert decision["broadcast_event_id"] == first_data["event_id"]
    assert env.event_count(STEP_EVENT) == 1
    assert env.event_count(REACTION_EVENT) == 1
    assert env.count("SELECT COUNT(*) FROM news_delivery_plans") == 1

    # Legacy observational plan never suppresses authored scenario handling or
    # enters tick advancement.
    assert legacy_delivery_suppressed(card_id) is False
    assert _delivery_plan_controls(card_id, "success") is False
    assert _delivery_plan_controls(card_id, "failure") is False
    summary = news_delivery.advance_deliveries(
        now=datetime.now(timezone.utc), plan_ids=[plan_id], register_embedded=False
    )
    assert summary["plans"] == []
    assert env.event_count(STEP_EVENT) == 1
    assert env.event_count(REACTION_EVENT) == 1

    # Same request key replay: cached response, no new broadcast/deliveries/
    # plan/marker/reaction.
    replay = _post(env, "/news/broadcast", body, actor=ALICE, key=key1)
    assert replay.status_code == 200, replay.text
    assert replay.headers.get("Idempotent-Replayed") == "true"
    assert replay.json() == first_data
    assert calls == [first_data["event_id"]]
    assert env.event_count(REACTION_EVENT) == 1
    assert env.event_count(STEP_EVENT) == 1
    assert env.count("SELECT COUNT(*) FROM news_delivery_plans") == 1

    # New key, same correlation: service replay; no second event/delivery/plan/
    # marker/reaction.
    same_corr = _post(
        env, "/news/broadcast", body, actor=ALICE, key=f"bc-same-{uuid4()}"
    )
    assert same_corr.status_code == 200, same_corr.text
    assert same_corr.json() == first_data
    assert calls == [first_data["event_id"]]
    assert env.event_count(REACTION_EVENT) == 1
    assert env.event_count(STEP_EVENT) == 1
    assert env.count("SELECT COUNT(*) FROM news_delivery_plans") == 1

    # Fresh correlation: a new broadcast exposure appends a new broadcast event
    # and legacy plan, and runs the reactor once for it (attention).
    corr2 = str(uuid4())
    fresh = _post(
        env,
        "/news/broadcast",
        {**body, "correlation_id": corr2},
        actor=ALICE,
        key=f"bc-2-{uuid4()}",
    )
    assert fresh.status_code == 200, fresh.text
    fresh_data = fresh.json()
    assert fresh_data["event_id"] != first_data["event_id"]
    assert fresh_data["delivered"] == 0  # BROADCAST deliveries are non-repeatable
    assert len(calls) == 2
    assert env.event_count(BROADCAST_EVENTS) == 2
    assert env.event_count(REACTION_EVENT) == 2
    assert env.event_count(STEP_EVENT) == 2
    assert env.count("SELECT COUNT(*) FROM news_delivery_plans") == 2
    plan2 = legacy.legacy_broadcast_plan_id(corr2)
    plan2_row = _plan_row(plan2)
    assert plan2_row is not None and plan2_row["owner_card_id"] is None
    step2 = _plan_steps(plan2)[0]
    assert step2["delivered_count"] == 0
    assert step2["published_at"] is not None

    # Observer timeline exposes the public broadcast step and timing, but not
    # the host decision/recipients; hidden truth and parent text never appear.
    obs = env.client.get(f"/world/delivery/plans/{plan_id}", headers=env.auth(BOB))
    assert obs.status_code == 200, obs.text
    obsv = obs.json()
    assert obsv["view"] == "observer"
    assert len(obsv["steps"]) == 1
    assert obsv["steps"][0]["status"] == "PUBLISHED"
    assert obsv["steps"][0]["published_at"] is not None
    assert obsv["steps"][0]["variant_id"] == variant_id
    assert "HIDDEN-BROADCAST-TRUTH" not in first.text
    assert "HIDDEN-BROADCAST-TRUTH" not in obs.text
    host = news_delivery.get_plan_timeline(plan_id)
    assert host["view"] == "host"
    assert host["steps"][0]["decision"]["broadcast_event_id"] == first_data["event_id"]
    assert "HIDDEN-BROADCAST-TRUTH" not in str(host)
    assert "BROADCAST-PARENT-TEXT-UNIFIED" not in first.text


# ---------------------------------------------------------------------------
# 6. Crash convergence: a failed reaction is retried once on replay
# ---------------------------------------------------------------------------


def test_failed_reaction_converges_on_replay_without_repeating_once_only(
    env, monkeypatch
) -> None:
    _, variant_id = env.seed_card(text="crash convergence root")
    env.db.follow(follower_id=BOB, followee_id=ALICE)
    env.db.follow(follower_id=BOT, followee_id=ALICE)
    promo_state = {"fail": True, "calls": 0, "ok": []}

    def _flaky_delivery_react(*, delivery_event, force: bool = False):
        promo_state["calls"] += 1
        if promo_state["fail"]:
            raise RuntimeError("simulated bot outage after promotion commit")
        promo_state["ok"].append(str(delivery_event.payload.get("to_player_id")))
        return []

    monkeypatch.setattr(
        api._commonbot_emergency_runner, "react_to_delivery", _flaky_delivery_react
    )
    promo_body = {
        "variant_id": variant_id,
        "from_actor_id": ALICE,
        "visibility_level": "NORMAL",
        "spend_cash": 2.0,
        "limit": 2,
    }
    key = f"crash-promo-{uuid4()}"
    first = _post(env, "/news/propagate", promo_body, actor=ALICE, key=key)
    assert first.status_code == 200, first.text
    assert first.json()["delivered"] == 2
    assert promo_state["calls"] == 1
    # The reactor failed before emitting anything: no reaction marker yet, and
    # the already-committed delivery/charge stand (business is not rolled back
    # by a best-effort bot outage).
    assert env.event_count(REACTION_EVENT) == 0
    assert env.count("SELECT COUNT(*) FROM news_delivery_receipts") == 2
    assert float(get_snapshot(ALICE).cash) == pytest.approx(10_000.0 - 2.0)

    # Same key replay: cached response, but the convergence hook retries the
    # once-only reaction for the existing exposure.
    promo_state["fail"] = False
    replay = _post(env, "/news/propagate", promo_body, actor=ALICE, key=key)
    assert replay.status_code == 200, replay.text
    assert replay.headers.get("Idempotent-Replayed") == "true"
    assert replay.json() == first.json()
    assert promo_state["calls"] == 2
    assert promo_state["ok"] == [BOT]
    assert env.event_count(REACTION_EVENT) == 1
    assert env.count("SELECT COUNT(*) FROM news_delivery_receipts") == 2
    assert float(get_snapshot(ALICE).cash) == pytest.approx(10_000.0 - 2.0)

    # A second replay converges on the marker and does not call the reactor.
    again = _post(env, "/news/propagate", promo_body, actor=ALICE, key=key)
    assert again.status_code == 200 and again.json() == first.json()
    assert promo_state["calls"] == 2
    assert env.event_count(REACTION_EVENT) == 1

    # Broadcast: same-correlation retry (new key) after a failed reaction
    # converges once; subsequent retries and key-replays do not fire again.
    bc_state = {"fail": True, "calls": 0, "ok": []}

    def _flaky_broadcast_react(*, broadcast_event, force: bool = False):
        bc_state["calls"] += 1
        if bc_state["fail"]:
            raise RuntimeError("simulated bot outage after broadcast commit")
        bc_state["ok"].append(str(broadcast_event.event_id))
        return []

    monkeypatch.setattr(
        api._commonbot_emergency_runner, "maybe_react", _flaky_broadcast_react
    )
    corr = str(uuid4())
    bc_body = {
        "variant_id": variant_id,
        "actor_id": ALICE,
        "channel": "GLOBAL_MANDATORY",
        "visibility_level": "NORMAL",
        "limit_users": 100,
        "correlation_id": corr,
    }
    bc_key = f"crash-bc-{uuid4()}"
    bc_first = _post(env, "/news/broadcast", bc_body, actor=ALICE, key=bc_key)
    assert bc_first.status_code == 200, bc_first.text
    bc_plan = legacy.legacy_broadcast_plan_id(corr)
    assert _plan_row(bc_plan) is not None
    assert bc_state["calls"] == 1
    assert env.event_count(REACTION_EVENT) == 1  # promotion marker only
    assert env.event_count(STEP_EVENT) == 2  # promotion + broadcast step

    bc_state["fail"] = False
    bc_same_corr = _post(
        env, "/news/broadcast", bc_body, actor=ALICE, key=f"crash-bc-retry-{uuid4()}"
    )
    assert bc_same_corr.status_code == 200, bc_same_corr.text
    assert bc_same_corr.json() == bc_first.json()
    assert bc_state["calls"] == 2
    assert bc_state["ok"] == [bc_first.json()["event_id"]]
    assert env.event_count(REACTION_EVENT) == 2
    assert env.event_count(STEP_EVENT) == 2
    assert env.count("SELECT COUNT(*) FROM news_delivery_plans") == 2

    # Key replay and another same-correlation retry converge on the marker.
    bc_replay = _post(env, "/news/broadcast", bc_body, actor=ALICE, key=bc_key)
    assert bc_replay.status_code == 200 and bc_replay.json() == bc_first.json()
    assert bc_state["calls"] == 2
    bc_again = _post(
        env, "/news/broadcast", bc_body, actor=ALICE, key=f"crash-bc-third-{uuid4()}"
    )
    assert bc_again.status_code == 200 and bc_again.json() == bc_first.json()
    assert bc_state["calls"] == 2
    assert env.event_count(REACTION_EVENT) == 2
