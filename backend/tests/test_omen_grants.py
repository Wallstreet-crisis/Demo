from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from ifrontier.infra.sqlite import db
from ifrontier.infra.sqlite import news_chain as news_chain_db
from ifrontier.services import news_tick
from ifrontier.services.news_tick import NewsTickEngine


class _FakeEvent:
    def __init__(self, payload=None, event_type="fake") -> None:
        self.payload = payload or {}
        self.event_type = event_type
        self.correlation_id = None

    def model_dump(self, mode="json"):
        return {"event_type": self.event_type, "payload": self.payload}


class _FakeNewsService:
    def __init__(self, users):
        self.users = list(users)
        self.deliveries = []
        self.created_cards = []

    def list_users(self, limit=5000):
        return list(self.users)

    def get_preset_news_params(self, *, kind, theme=None):
        return {}

    def get_preset_template(self, *, kind, symbols):
        return f"{kind}:{','.join(symbols or [])}"

    def create_card(
        self,
        *,
        kind,
        image_anchor_id=None,
        image_uri=None,
        truth_payload=None,
        symbols=None,
        tags=None,
        actor_id=None,
        correlation_id=None,
        **kwargs,
    ):
        card_id = f"card:{uuid4()}"
        self.created_cards.append(
            {
                "card_id": card_id,
                "kind": kind,
                "truth_payload": dict(truth_payload or {}),
                "symbols": list(symbols or []),
            }
        )
        return card_id, _FakeEvent({"card_id": card_id, "kind": kind})

    def emit_variant(
        self,
        *,
        card_id,
        author_id,
        text,
        parent_variant_id=None,
        influence_cost=0.0,
        risk_roll=None,
        correlation_id=None,
    ):
        variant_id = f"variant:{uuid4()}"
        return variant_id, _FakeEvent({"variant_id": variant_id, "card_id": card_id})

    def deliver_variant(
        self,
        *,
        variant_id,
        to_player_id,
        from_actor_id,
        visibility_level,
        delivery_reason,
        correlation_id=None,
    ):
        delivery_id = f"delivery:{uuid4()}"
        self.deliveries.append(
            {
                "variant_id": variant_id,
                "to_player_id": to_player_id,
                "delivery_reason": delivery_reason,
            }
        )
        return delivery_id, _FakeEvent(
            {
                "delivery_id": delivery_id,
                "variant_id": variant_id,
                "to_player_id": to_player_id,
            }
        )


async def _inline_to_thread(func, *args, **kwargs):
    return func(*args, **kwargs)


@pytest.fixture
def isolated_room(tmp_path, monkeypatch):
    room = f"test-omen-{uuid4().hex}"
    token = db.room_id_var.set(room)
    monkeypatch.setattr(db, "_get_db_path", lambda room_id: tmp_path / f"{room_id}.db")
    monkeypatch.setattr(news_tick.asyncio, "to_thread", _inline_to_thread)
    db.close_connection(room)
    yield room
    db.close_connection(room)
    db.room_id_var.reset(token)


def _make_engine(users):
    service = _FakeNewsService(users)
    engine = NewsTickEngine(
        event_store=MagicMock(),
        news_service=service,
        broadcaster=None,
    )
    return engine, service


def _create_chain(*, grant_count, symbols=None, grant_extra=None, interval=10):
    base = datetime.now(timezone.utc)
    t0 = base + timedelta(seconds=600)
    chain_id = f"chain:{uuid4()}"
    news_chain_db.create_news_chain(
        chain_id=chain_id,
        root_card_id=f"card:{uuid4()}",
        kind="MAJOR_EVENT",
        seed=7,
        t0_at=t0.isoformat(),
        omen_interval_seconds=interval,
        abort_probability=0.0,
        grant_count=grant_count,
        symbols=symbols,
        extra_truth=grant_extra,
    )
    return chain_id, base, t0


def _tick_omen_round(engine, chain_id, now):
    due = [c for c in news_chain_db.list_due_chains(now.isoformat(), limit=100) if c["chain_id"] == chain_id]
    assert due, "chain should be due"
    result = asyncio.run(engine._tick_one_chain(now=now, chain=due[0]))
    omen_actions = [a for a in result["actions"] if a["type"] == "omen_emitted"]
    assert len(omen_actions) == 1
    return omen_actions[0]


def test_no_suppression_delivers_to_deduped_valid_candidates(isolated_room):
    news_chain_db.init_news_chain_schema()
    chain_id, base, _ = _create_chain(grant_count=3, symbols=["AAA", "BBB"])
    engine, service = _make_engine(["u1", "u2", "u3", "u1", "", "  ", "system", "SYSTEM"])

    action = _tick_omen_round(engine, chain_id, base + timedelta(seconds=1))

    assert action["suppressed"] == 0
    assert action["suppression_left"] == 0.0
    assert set(action["delivered_to"]) == {"u1", "u2", "u3"}
    assert len(action["delivered_to"]) == 3
    record = news_chain_db.get_news_chain(chain_id)
    assert record.suppression_budget_grants == 0
    assert record.suppression_budget_total == 0.0
    assert record.grant_count == 3
    assert record.symbols == ["AAA", "BBB"]
    assert service.created_cards[-1]["symbols"] == ["AAA", "BBB"]


def test_partial_suppression_reduces_deliveries(isolated_room):
    news_chain_db.init_news_chain_schema()
    chain_id, base, _ = _create_chain(grant_count=3)
    news_chain_db.add_suppression_budget(chain_id, 1.0)
    engine, _ = _make_engine(["u1", "u2", "u3", "u4", "u5"])

    action = _tick_omen_round(engine, chain_id, base + timedelta(seconds=1))

    assert action["suppressed"] == 1
    assert action["suppression_left"] == 0.0
    assert len(action["delivered_to"]) == 2
    assert len(set(action["delivered_to"])) == 2
    record = news_chain_db.get_news_chain(chain_id)
    assert record.suppression_budget_grants == 0
    assert record.suppression_budget_total == 1.0


def test_delivery_recovers_after_suppression_budget_exhausted(isolated_room):
    news_chain_db.init_news_chain_schema()
    chain_id, base, _ = _create_chain(grant_count=2)
    news_chain_db.add_suppression_budget(chain_id, 1.0)
    engine, _ = _make_engine(["u1", "u2", "u3", "u4"])

    first = _tick_omen_round(engine, chain_id, base + timedelta(seconds=1))
    assert first["suppressed"] == 1
    assert first["suppression_left"] == 0.0
    assert len(first["delivered_to"]) == 1

    second = _tick_omen_round(engine, chain_id, base + timedelta(seconds=20))
    assert second["suppressed"] == 0
    assert second["suppression_left"] == 0.0
    assert len(second["delivered_to"]) == 2
    assert len(set(second["delivered_to"])) == 2


def test_suppression_cost_capped_by_candidate_count(isolated_room):
    news_chain_db.init_news_chain_schema()
    chain_id, base, _ = _create_chain(grant_count=5)
    news_chain_db.add_suppression_budget(chain_id, 3.0)
    # 去重、去空、去 system 后只有 1 个有效候选
    engine, _ = _make_engine(["u1", "u1", "", "system", "SYSTEM", "  "])

    first = _tick_omen_round(engine, chain_id, base + timedelta(seconds=1))
    assert first["suppressed"] == 1
    assert first["suppression_left"] == 2.0
    assert first["delivered_to"] == []
    assert news_chain_db.get_news_chain(chain_id).suppression_budget_grants == 2

    second = _tick_omen_round(engine, chain_id, base + timedelta(seconds=20))
    assert second["suppressed"] == 1
    assert second["suppression_left"] == 1.0

    third = _tick_omen_round(engine, chain_id, base + timedelta(seconds=40))
    assert third["suppressed"] == 1
    assert third["suppression_left"] == 0.0
    assert third["delivered_to"] == []

    fourth = _tick_omen_round(engine, chain_id, base + timedelta(seconds=60))
    assert fourth["suppressed"] == 0
    assert fourth["delivered_to"] == ["u1"]


def test_zero_quota_does_not_fall_back_to_budget(isolated_room):
    news_chain_db.init_news_chain_schema()
    chain_id, base, _ = _create_chain(grant_count=0)
    news_chain_db.add_suppression_budget(chain_id, 2.0)
    engine, _ = _make_engine(["u1", "u2", "u3"])

    first = _tick_omen_round(engine, chain_id, base + timedelta(seconds=1))
    assert first["suppressed"] == 0
    assert first["suppression_left"] == 2.0
    assert first["delivered_to"] == []
    assert news_chain_db.get_news_chain(chain_id).suppression_budget_grants == 2

    assert news_chain_db.consume_suppression_budget(chain_id, 0) == (0, 2.0)
    second = _tick_omen_round(engine, chain_id, base + timedelta(seconds=20))
    assert second["suppressed"] == 0
    assert second["delivered_to"] == []
    assert news_chain_db.get_news_chain(chain_id).suppression_budget_grants == 2


def test_restart_preserves_schema_data_and_budget(isolated_room):
    news_chain_db.init_news_chain_schema()
    chain_id, base, _ = _create_chain(grant_count=2, symbols=["AAA", "BBB"])
    news_chain_db.add_suppression_budget(chain_id, 1.0)

    db.close_connection(isolated_room)
    news_chain_db.init_news_chain_schema()
    record = news_chain_db.get_news_chain(chain_id)
    assert record is not None
    assert record.grant_count == 2
    assert record.symbols == ["AAA", "BBB"]
    assert record.suppression_budget_grants == 1
    assert record.suppression_budget_total == 1.0

    engine, service = _make_engine(["u1", "u2", "u3"])
    first = _tick_omen_round(engine, chain_id, base + timedelta(seconds=1))
    assert first["suppressed"] == 1
    assert len(first["delivered_to"]) == 1
    assert service.created_cards[-1]["symbols"] == ["AAA", "BBB"]

    db.close_connection(isolated_room)
    news_chain_db.init_news_chain_schema()
    record = news_chain_db.get_news_chain(chain_id)
    assert record.suppression_budget_grants == 0
    assert record.suppression_budget_total == 1.0

    second = _tick_omen_round(engine, chain_id, base + timedelta(seconds=20))
    assert second["suppressed"] == 0
    assert len(second["delivered_to"]) == 2


def test_legacy_table_migration_preserves_rows_and_is_conservative(isolated_room):
    conn = db.get_connection()
    conn.executescript(
        """
        CREATE TABLE news_chains (
            chain_id TEXT PRIMARY KEY,
            root_card_id TEXT NOT NULL,
            current_card_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            omen_interval_seconds INTEGER NOT NULL DEFAULT 3600,
            abort_probability REAL NOT NULL DEFAULT 0.0,
            phase TEXT NOT NULL DEFAULT 'INCUBATING',
            next_publish_at TEXT,
            created_at TEXT NOT NULL,
            seed INTEGER NOT NULL,
            t0_at TEXT,
            resolved_at TEXT,
            extra_truth_json TEXT,
            suppression_budget_grants INTEGER DEFAULT 0,
            suppression_budget_total REAL DEFAULT 0.0
        );
        """
    )
    now = datetime.now(timezone.utc).isoformat()
    rows = [
        ("legacy-unpaid", "c1", "MAJOR_EVENT", 3, 0.0, "{}"),
        ("legacy-paid", "c2", "MAJOR_EVENT", 2, 2.0, "{}"),
        (
            "legacy-extra",
            "c3",
            "MAJOR_EVENT",
            1,
            0.0,
            json.dumps({"grant_count": 2, "symbols": ["XYZ"]}),
        ),
    ]
    for chain_id, card_id, kind, grants, total, extra in rows:
        conn.execute(
            """
            INSERT INTO news_chains (
                chain_id, root_card_id, current_card_id, kind,
                omen_interval_seconds, abort_probability, phase,
                next_publish_at, created_at, seed, t0_at,
                extra_truth_json, suppression_budget_grants, suppression_budget_total
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                chain_id,
                card_id,
                card_id,
                kind,
                10,
                0.0,
                "INCUBATING",
                now,
                now,
                1,
                now,
                extra,
                grants,
                total,
            ),
        )
    conn.commit()

    news_chain_db.init_news_chain_schema()
    news_chain_db.init_news_chain_schema()

    cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(news_chains)").fetchall()}
    assert {"grant_count", "symbols"}.issubset(cols)
    assert news_chain_db.count_chains_by_status("INCUBATING") == 3

    unpaid = news_chain_db.get_news_chain("legacy-unpaid")
    assert unpaid.grant_count == 0
    assert unpaid.suppression_budget_grants == 0
    assert unpaid.suppression_budget_total == 0.0
    assert unpaid.symbols == []

    paid = news_chain_db.get_news_chain("legacy-paid")
    assert paid.grant_count == 0
    assert paid.suppression_budget_grants == 2
    assert paid.suppression_budget_total == 2.0

    extra = news_chain_db.get_news_chain("legacy-extra")
    assert extra.grant_count == 2
    assert extra.symbols == ["XYZ"]
    assert extra.suppression_budget_grants == 0


def test_extra_truth_does_not_override_schedule_and_list_all_chains_fields(isolated_room):
    news_chain_db.init_news_chain_schema()
    base = datetime.now(timezone.utc)
    t0 = base + timedelta(seconds=600)
    chain_id = f"chain:{uuid4()}"
    root_card_id = f"card:{uuid4()}"
    extra_truth = {
        "next_omen_at": "2099-01-01T00:00:00+00:00",
        "major_card_id": "wrong",
        "t0_at": "1999-01-01T00:00:00+00:00",
        "next_publish_at": "1999-01-01T00:00:00+00:00",
        "phase": "RESOLVED",
        "grant_count": 999,
        "symbols": ["BAD"],
        "omen_interval_seconds": 999,
        "abort_probability": 1.0,
        "seed": 999,
        "theme": "WAR",
        "impact_map": {"GOOD": "UP"},
    }
    news_chain_db.create_news_chain(
        chain_id=chain_id,
        root_card_id=root_card_id,
        kind="MAJOR_EVENT",
        seed=7,
        t0_at=t0.isoformat(),
        omen_interval_seconds=10,
        abort_probability=0.0,
        grant_count=2,
        symbols=["GOOD"],
        extra_truth=extra_truth,
    )

    due = news_chain_db.list_due_chains((base + timedelta(seconds=1)).isoformat(), limit=50)
    chain = next(c for c in due if c["chain_id"] == chain_id)
    assert "next_omen_at" not in chain and "major_card_id" not in chain
    assert chain["phase"] == "INCUBATING"
    assert chain["t0_at"] == t0.isoformat()
    assert chain["grant_count"] == 2
    assert chain["symbols"] == ["GOOD"]
    assert chain["omen_interval_seconds"] == 10
    assert chain["abort_probability"] == 0.0
    assert chain["seed"] == 7
    assert chain["theme"] == "WAR"
    assert chain["impact_map"] == {"GOOD": "UP"}

    listed = news_chain_db.list_all_chains(limit=50)
    row = next(r for r in listed if r["chain_id"] == chain_id)
    assert row["root_card_id"] == root_card_id
    assert row["next_publish_at"]
    assert row["grant_count"] == 2
    assert row["symbols"] == ["GOOD"]
    assert row["suppression_budget_grants"] == 0
    assert row["suppression_budget_total"] == 0.0

    engine, service = _make_engine(["u1", "u2", "u3", "u4"])
    action = _tick_omen_round(engine, chain_id, base + timedelta(seconds=1))
    assert len(action["delivered_to"]) == 2
    omen_card = service.created_cards[-1]
    assert omen_card["symbols"] == ["GOOD"]
    assert omen_card["truth_payload"]["impact_map"] == {"GOOD": "UP"}


def test_start_chain_stores_quota_symbols_and_zero_initial_budget(isolated_room):
    news_chain_db.init_news_chain_schema()
    engine, service = _make_engine([])

    result = engine.start_chain(
        kind="MAJOR_EVENT",
        actor_id="user:starter",
        t0_seconds=60,
        omen_interval_seconds=10,
        abort_probability=0.0,
        grant_count=2,
        seed=7,
        symbols=["GOOD"],
        extra_truth={
            "t0_at": "1999-01-01T00:00:00+00:00",
            "phase": "RESOLVED",
            "grant_count": 999,
            "symbols": ["BAD"],
            "theme": "WAR",
        },
    )

    card_truth = service.created_cards[-1]["truth_payload"]
    assert card_truth["phase"] == "INCUBATING"
    assert card_truth.get("grant_count") != 999
    assert card_truth["symbols"] == ["GOOD"]
    assert card_truth["t0_at"] == result["t0_at"].isoformat()
    assert card_truth["theme"] == "WAR"

    record = news_chain_db.get_news_chain(result["chain_id"])
    assert record.grant_count == 2
    assert record.symbols == ["GOOD"]
    assert record.suppression_budget_grants == 0
    assert record.suppression_budget_total == 0.0
