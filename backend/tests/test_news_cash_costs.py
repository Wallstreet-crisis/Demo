"""Cash costs for mutation and propagation.

Migrated to the P2 visible-diff / cumulative billing direction (design 22):
mutation is charged by visible edit units, not by the new full text length;
``spend_cash`` is only a maximum budget; the old linear rate remains available
through ``IF_NEWS_MUTATE_CASH_PER_CHAR`` + ``IF_NEWS_MUTATION_GROWTH_RATIO=1``.
The editor now needs a lawful read of the parent version (ownership of the
root here), matching the new permission model.
"""

from __future__ import annotations

import sys
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.app.main import app
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot

client = TestClient(app)


def test_news_mutate_spends_cash_by_visible_edit_units(monkeypatch) -> None:
    monkeypatch.setenv("IF_NEWS_MUTATION_FIRST_CHAR_CASH", "0.5")
    monkeypatch.setenv("IF_NEWS_MUTATION_GROWTH_RATIO", "2.0")
    monkeypatch.delenv("IF_NEWS_MUTATE_CASH_PER_CHAR", raising=False)

    editor = f"user:mutate:editor:{uuid4()}"
    create_account(editor, owner_type="user", initial_cash=3000.0)

    # Create a card + initial variant (GM/system-only endpoint)
    resp = client.post(
        "/news/cards",
        json={"actor_id": "system", "kind": "RUMOR", "symbols": [], "tags": []},
    )
    assert resp.status_code == 200
    card_id = resp.json()["card_id"]

    resp = client.post(
        "/news/variants/emit",
        json={"card_id": card_id, "author_id": "system", "text": "base"},
    )
    assert resp.status_code == 200
    parent_variant_id = resp.json()["variant_id"]

    # The editor must be able to read the version they rewrite (root ownership).
    grant = client.post(
        "/news/ownership/grant",
        json={"card_id": card_id, "to_user_id": editor, "granter_id": "system"},
    )
    assert grant.status_code == 200

    # mutate: "base" -> "abcd" is 4 visible edit units.  With p=0.5, r=2:
    # F(4) = 0.5 * (2^4 - 1) = 7.5  (not len("abcd") * 0.5 = 2.0).
    resp = client.post(
        "/news/variants/mutate",
        json={"parent_variant_id": parent_variant_id, "editor_id": editor, "new_text": "abcd"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["edit_units"] == 4
    assert abs(float(body["cost_cash"]) - 7.5) < 1e-6
    assert body["depth"] == 1 and body["is_rewritten"] is True

    snap = get_snapshot(editor)
    assert abs(float(snap.cash) - 2992.5) < 1e-6


def test_news_propagate_cost_increases_with_mutation_depth(monkeypatch) -> None:
    # base per delivery = 1.0, mutation_mult = 0.5
    monkeypatch.setenv("IF_NEWS_PROPAGATE_CASH_PER_DELIVERY", "1.0")
    monkeypatch.setenv("IF_NEWS_PROPAGATE_MUTATION_MULT", "0.5")
    # Linear legacy rate (p=0.5 per visible unit) so the edit "base" -> "m1"
    # (4 units) costs 2.0 and the intent of this test stays focused on depth.
    monkeypatch.setenv("IF_NEWS_MUTATE_CASH_PER_CHAR", "0.5")
    monkeypatch.setenv("IF_NEWS_MUTATION_GROWTH_RATIO", "1.0")
    monkeypatch.delenv("IF_NEWS_MUTATION_FIRST_CHAR_CASH", raising=False)

    actor = f"user:prop:actor:{uuid4()}"
    f1 = f"user:prop:f1:{uuid4()}"
    f2 = f"user:prop:f2:{uuid4()}"

    create_account(actor, owner_type="user", initial_cash=3000.0)

    # Build follower graph
    r = client.post("/social/follow", json={"follower_id": f1, "followee_id": actor})
    assert r.status_code == 200
    r = client.post("/social/follow", json={"follower_id": f2, "followee_id": actor})
    assert r.status_code == 200

    # Create a card + initial variant (GM/system-only endpoint)
    resp = client.post(
        "/news/cards",
        json={"actor_id": "system", "kind": "RUMOR", "symbols": [], "tags": []},
    )
    assert resp.status_code == 200
    card_id = resp.json()["card_id"]

    resp = client.post(
        "/news/variants/emit",
        json={"card_id": card_id, "author_id": "system", "text": "base"},
    )
    assert resp.status_code == 200
    parent_variant_id = resp.json()["variant_id"]

    # Actor needs read access to the parent being rewritten.
    grant = client.post(
        "/news/ownership/grant",
        json={"card_id": card_id, "to_user_id": actor, "granter_id": "system"},
    )
    assert grant.status_code == 200

    # One mutation => depth=1.  spend_cash is a max budget (5.0), not the
    # charged amount: actual cost is 4 units * 0.5 = 2.0.
    resp = client.post(
        "/news/variants/mutate",
        json={"parent_variant_id": parent_variant_id, "editor_id": actor, "new_text": "m1", "spend_cash": 5.0},
    )
    assert resp.status_code == 200, resp.text
    mutated = resp.json()
    mutated_variant_id = mutated["new_variant_id"]
    assert mutated["edit_units"] == 4
    assert abs(float(mutated["cost_cash"]) - 2.0) < 1e-6
    assert mutated["depth"] == 1

    # depth=1 => per_delivery_cost = 1.0 * (1 + 1*0.5) = 1.5
    # budget=2.9 => affordable=1 => should deliver to only 1 follower
    resp = client.post(
        "/news/propagate",
        json={
            "variant_id": mutated_variant_id,
            "from_actor_id": actor,
            "visibility_level": "NORMAL",
            "spend_cash": 2.9,
            "limit": 50,
        },
    )
    assert resp.status_code == 200
    assert resp.json()["delivered"] == 1

    snap = get_snapshot(actor)
    # 3000 - 2.0(mutate, actual quote not the 5.0 budget) - 1.5(propagate) = 2996.5
    assert abs(float(snap.cash) - 2996.5) < 1e-6
