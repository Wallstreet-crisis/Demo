from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.app.main import app

client = TestClient(app)


def test_suppression_budget_reduces_omen_delivery() -> None:
    u1 = f"user:suppress:u1:{uuid4()}"
    u2 = f"user:suppress:u2:{uuid4()}"

    # Ensure users exist
    resp = client.post("/social/follow", json={"follower_id": u2, "followee_id": u1})
    assert resp.status_code == 200

    resp = client.post(
        "/news/chains/start",
        json={
            "kind": "MAJOR_EVENT",
            "actor_id": u1,
            "t0_seconds": 30,
            "omen_interval_seconds": 10,
            "abort_probability": 0.0,
            "grant_count": 1,
            "seed": 42,
        },
    )
    assert resp.status_code == 200
    chain_id = resp.json()["chain_id"]

    # Add suppression budget >= grant_count, so omen should be generated but not delivered
    resp = client.post(
        "/news/suppress",
        json={
            "actor_id": "user:rich",
            "chain_id": chain_id,
            "spend_influence": 1.0,
            "scope": "chain",
        },
    )
    assert resp.status_code == 200

    # Tick slightly after the chain was created so its first omen round is due
    # while the chain is still INCUBATING (well before T0).
    tick_at = datetime.now(timezone.utc) + timedelta(seconds=1)
    resp = client.post(
        "/news/tick",
        json={"now_iso": tick_at.isoformat(), "limit": 10},
    )
    assert resp.status_code == 200

    chains = resp.json()["chains"]
    target = [ch for ch in chains if ch["chain_id"] == chain_id]
    assert len(target) == 1

    # The same tick also runs ``_periodic_spawn``, which may create unrelated
    # system chains that deliver their own omens.  Only the chain whose
    # propagation budget we paid for is under test here.
    omen_actions = [
        action
        for action in target[0].get("actions", [])
        if action.get("type") == "omen_emitted"
    ]
    assert omen_actions

    # The omen is still generated, but the paid suppression budget consumes the
    # grant so nobody receives it.
    assert all(int(action.get("suppressed") or 0) >= 1 for action in omen_actions)
    assert all(len(action.get("delivered_to") or []) == 0 for action in omen_actions)
