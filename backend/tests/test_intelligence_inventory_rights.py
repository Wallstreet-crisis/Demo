"""P1.5 intelligence inventory, special rights and world-intervention cards.

The tests exercise the real room stack (isolated SQLite room, ledger, event
store, rights registry, ownership and HTTP auth) and cover:

* hoarding two independent world-war cards and consuming each credential once,
  with each consumption executing its trusted world action (real world fact +
  plot instance + publication, not a fake simulated receipt);
* MANUAL holdings: no text/credential before activation, transfer before
  activation, activation delivers the deferred credential to the new holder;
* resale: atomic cash swap (conserved), ownership + credential move, original
  holder keeps read history but loses exclusive/resale/consume rights; the new
  holder can resell again and the buyer can consume;
* destroy: intervention credential cancelled, resale/consume/activate blocked,
  traceable stub and receipt remain;
* independent inventory query beyond the 50-item inbox window;
* copied news text creates no instance, right or credential;
* verify/disclose rights, receipt access and rollback on failure.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

from news_market_test_support import MarketEnv, market_env, news_db  # noqa: F401
from ifrontier.infra.sqlite import db, news_market as market_db
from ifrontier.services.news import NewsService

WAR_RIGHTS = {
    "hold": True,
    "resale": True,
    "cite": True,
    "verify": True,
    "disclose": True,
    "intervene": True,
    "intervention_kind": "WORLD_WAR_LAUNCH",
}

#: Server-authored trusted action carried by every world-war offer.  It is
#: stored in the offer's content (never supplied by a player request) and
#: auto-numbers occurrences so two independent holdings can each start a war.
WORLD_ACTION = {
    "version": 1,
    "kind": "WORLD_WAR_LAUNCH",
    "template_key": "world-war",
    "participants": ["polity:north", "polity:south"],
    "fact_prefix": "world:war",
    "subject": "world:war",
    "scope": ["world:war", "company:AAA"],
    "publication": {
        "summary": "World war launch.",
        "kind": "WORLD_EVENT",
        "symbols": ["AAA"],
        "tags": ["world_war"],
    },
}


def _count(sql: str, params: tuple = ()) -> int:
    row = db.get_connection().execute(sql, params).fetchone()
    return int(row[0]) if row is not None else 0


def _war_offer(env: MarketEnv, *, price: float = 3000.0, text: str = "world war launch", rights: dict | None = None):
    return env.create_offer(
        kind="WORLD_EVENT",
        price_cash=price,
        delivery_mode="IMMEDIATE",
        text_template=text,
        description=text,
        tags=["war"],
        rights=dict(WAR_RIGHTS if rights is None else rights),
        stock_total=1,
        world_action=dict(WORLD_ACTION),
    )


def _buy(env: MarketEnv, offer: dict, *, actor: str = "alice", key: str | None = None, **extra):
    body = {"offer_id": offer["offer_id"], **extra}
    resp = env.post("/news/market/purchase", actor=actor, key=key or f"buy-{uuid4()}", body=body)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _credential_row(credential_id: str):
    return db.get_connection().execute(
        "SELECT credential_id, kind, holder_id, status, version FROM rights WHERE credential_id = ?",
        (credential_id,),
    ).fetchone()


def _credential_events(credential_id: str):
    return [
        dict(r)
        for r in db.get_connection().execute(
            "SELECT event_type, actor_id, from_holder, to_holder, holder_id FROM right_events WHERE credential_id = ? ORDER BY rowid ASC",
            (credential_id,),
        ).fetchall()
    ]


# ---------------------------------------------------------------------------
# Two independent world-war cards: hoard, consume separately, duplicates
# ---------------------------------------------------------------------------


def test_hoarded_world_war_cards_consume_independently_once_each(market_env: MarketEnv) -> None:
    env = market_env
    first_offer = _war_offer(env, price=3000.0, text="war card alpha")
    second_offer = _war_offer(env, price=3500.0, text="war card beta")

    first = _buy(env, first_offer, key=f"war1-{uuid4()}")
    second = _buy(env, second_offer, key=f"war2-{uuid4()}")
    assert first["instance_id"] != second["instance_id"]
    assert first["credential_id"] and second["credential_id"]
    assert first["credential_id"] != second["credential_id"]
    assert first["rights"]["intervene"] is True
    assert first["rights"]["resale"] is True
    assert first["rights"]["disclose"] is True
    assert env.cash("alice") == pytest.approx(100_000.0 - 3000.0 - 3500.0)

    # Two independent holdings, two independent live credentials.
    inv = env.get("/news/inventory", actor="alice").json()
    assert inv["count"] == 2
    by_id = {it["instance_id"]: it for it in inv["items"]}
    assert by_id[first["instance_id"]]["intervene_allowed"] is True
    assert by_id[second["instance_id"]]["intervene_allowed"] is True
    assert by_id[first["instance_id"]]["text"] == "war card alpha"
    assert by_id[second["instance_id"]]["text"] == "war card beta"
    for body in (first, second):
        cred = _credential_row(body["credential_id"])
        assert cred is not None
        assert cred["kind"] == "WORLD_INTERVENTION"
        assert cred["holder_id"] == env.actors["alice"]
        assert cred["status"] == "ACTIVE"

    # Consume the first card: only its credential is spent.
    consume_key = f"consume1-{uuid4()}"
    consumed1 = env.post(
        f"/news/inventory/{first['instance_id']}/consume",
        actor="alice",
        key=consume_key,
        body={},
    )
    assert consumed1.status_code == 200, consumed1.text
    effect1 = consumed1.json()
    assert effect1["action"] == "WORLD_WAR_LAUNCH"
    assert effect1["world_effect"]["action"] == "WORLD_WAR_LAUNCH"
    assert effect1["world_effect"]["effect_ref"].endswith(first["instance_id"])
    assert effect1["status"] == "CONSUMED"
    assert effect1["resale_allowed"] is False
    assert effect1["rights"]["intervene"] is False
    assert effect1["rights"]["resale"] is False
    assert _credential_row(first["credential_id"])["status"] == "USED"
    assert _credential_row(second["credential_id"])["status"] == "ACTIVE"
    # Ownership remains for reading/history; only the consumable right is gone.
    assert news_db.get_card_owner(first["card_id"]) == env.actors["alice"]

    inv_after_first = {it["instance_id"]: it for it in env.get("/news/inventory", actor="alice").json()["items"]}
    assert inv_after_first[first["instance_id"]]["status"] == "CONSUMED"
    assert inv_after_first[first["instance_id"]]["intervene_allowed"] is False
    assert inv_after_first[first["instance_id"]]["resale_allowed"] is False
    assert inv_after_first[first["instance_id"]]["text"] == "war card alpha"
    assert inv_after_first[second["instance_id"]]["status"] == "ACTIVE"
    assert inv_after_first[second["instance_id"]]["intervene_allowed"] is True

    # Same key replays the first result; no second execution or second stub.
    replay = env.post(
        f"/news/inventory/{first['instance_id']}/consume",
        actor="alice",
        key=consume_key,
        body={},
    )
    assert replay.status_code == 200, replay.text
    assert replay.headers.get("Idempotent-Replayed") == "true"
    assert replay.json() == effect1
    assert _count("SELECT COUNT(*) FROM news_inventory_events WHERE event_type = 'CONSUMED'") == 1
    assert _count("SELECT COUNT(*) FROM news_market_receipts WHERE receipt_type = 'CONSUME'") == 1
    assert _count("SELECT COUNT(*) FROM right_events WHERE credential_id = ? AND event_type = 'USED'", (first["credential_id"],)) == 1

    # A fresh key cannot execute the same card twice.
    duplicate = env.post(
        f"/news/inventory/{first['instance_id']}/consume",
        actor="alice",
        key=f"consume-dup-{uuid4()}",
        body={},
    )
    assert duplicate.status_code == 409, duplicate.text
    assert "INTERVENTION_ALREADY_CONSUMED" in duplicate.json()["detail"]
    assert _count("SELECT COUNT(*) FROM news_inventory_events WHERE event_type = 'CONSUMED'") == 1
    assert _count("SELECT COUNT(*) FROM news_market_receipts WHERE receipt_type = 'CONSUME'") == 1
    # Undeclared world actions are refused rather than performed.
    assert _count("SELECT COUNT(*) FROM news_inventory_events WHERE event_type = 'CONSUMED'") == 1

    # The second card still consumes, with its own effect and credential event.
    consumed2 = env.post(
        f"/news/inventory/{second['instance_id']}/consume",
        actor="alice",
        key=f"consume2-{uuid4()}",
        body={},
    )
    assert consumed2.status_code == 200, consumed2.text
    effect2 = consumed2.json()
    assert effect2["world_effect"]["effect_ref"].endswith(second["instance_id"])
    assert effect2["world_effect"]["effect_ref"] != effect1["world_effect"]["effect_ref"]
    assert effect2["credential_id"] == second["credential_id"]
    assert _credential_row(second["credential_id"])["status"] == "USED"
    assert _count("SELECT COUNT(*) FROM news_inventory_events WHERE event_type = 'CONSUMED'") == 2
    assert _count("SELECT COUNT(*) FROM news_market_receipts WHERE receipt_type = 'CONSUME'") == 2
    assert _count("SELECT COUNT(*) FROM right_events WHERE event_type = 'USED'") == 2

    # Consumed stubs cannot be resold, destroyed again or used again.
    for path, body, code in (
        ("transfer", {"to_user_id": env.actors["bob"]}, "RESALE_NOT_ALLOWED"),
        ("destroy", {}, "INSTANCE_ALREADY_CONSUMED"),
        ("consume", {}, "INTERVENTION_ALREADY_CONSUMED"),
    ):
        resp = env.post(
            f"/news/inventory/{first['instance_id']}/{path}",
            actor="alice",
            key=f"after-{path}-{uuid4()}",
            body=body,
        )
        assert resp.status_code == 409, (path, resp.text)
        assert code in resp.json()["detail"]
    assert env.cash("alice") == pytest.approx(100_000.0 - 3000.0 - 3500.0)
    assert _count("SELECT COUNT(*) FROM news_inventory_events WHERE event_type = 'DESTROYED'") == 0


# ---------------------------------------------------------------------------
# MANUAL: pending credential only after activation
# ---------------------------------------------------------------------------


def test_manual_world_card_does_not_deliver_intervention_right_before_activation(market_env: MarketEnv) -> None:
    env = market_env
    offer = env.create_offer(
        kind="WORLD_EVENT",
        price_cash=2000.0,
        delivery_mode="MANUAL",
        text_template="manual war card",
        description="manual war card",
        tags=["war"],
        rights=dict(WAR_RIGHTS),
        world_action=dict(WORLD_ACTION),
    )
    bought = _buy(env, offer, key=f"mwar-buy-{uuid4()}")
    inst = bought["instance_id"]
    assert bought["status"] == "HELD"
    assert bought["credential_id"] is None
    assert bought["rights"]["intervene"] is False
    assert _count("SELECT COUNT(*) FROM rights") == 0

    early = env.post(
        f"/news/inventory/{inst}/consume",
        actor="alice",
        key=f"mwar-early-{uuid4()}",
        body={},
    )
    assert early.status_code == 409, early.text
    assert "INSTANCE_NOT_ACTIVE" in early.json()["detail"]
    assert _count("SELECT COUNT(*) FROM news_inventory_events WHERE event_type = 'CONSUMED'") == 0
    assert _count("SELECT COUNT(*) FROM right_events WHERE event_type = 'USED'") == 0

    activated = env.post(
        f"/news/inventory/{inst}/activate",
        actor="alice",
        key=f"mwar-act-{uuid4()}",
        body={},
    )
    assert activated.status_code == 200, activated.text
    act = activated.json()
    credential_id = act["credential_id"]
    assert credential_id and credential_id.endswith(inst)
    assert act["intervention_kind"] == "WORLD_WAR_LAUNCH"
    cred = _credential_row(credential_id)
    assert cred is not None and cred["kind"] == "WORLD_INTERVENTION" and cred["status"] == "ACTIVE"
    assert cred["holder_id"] == env.actors["alice"]
    inv_item = env.get("/news/inventory", actor="alice").json()["items"][0]
    assert inv_item["status"] == "ACTIVE"
    assert inv_item["intervene_allowed"] is True
    assert inv_item["text"] == "manual war card"

    bad_action = env.post(
        f"/news/inventory/{inst}/consume",
        actor="alice",
        key=f"mwar-bad-{uuid4()}",
        body={"action": "NUKE_CITY"},
    )
    assert bad_action.status_code == 400, bad_action.text
    assert "ACTION_NOT_DECLARED" in bad_action.json()["detail"]
    assert _credential_row(credential_id)["status"] == "ACTIVE"

    ok = env.post(
        f"/news/inventory/{inst}/consume",
        actor="alice",
        key=f"mwar-consume-{uuid4()}",
        body={"action": "WORLD_WAR_LAUNCH"},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["status"] == "CONSUMED"
    assert _credential_row(credential_id)["status"] == "USED"
    assert _count("SELECT COUNT(*) FROM news_inventory_events WHERE event_type = 'CONSUMED'") == 1


def test_transfer_before_manual_activation_moves_pending_right_to_new_owner(market_env: MarketEnv) -> None:
    env = market_env
    offer = env.create_offer(
        kind="WORLD_EVENT",
        price_cash=1500.0,
        delivery_mode="MANUAL",
        text_template="transferable manual war card",
        description="transferable manual war card",
        rights=dict(WAR_RIGHTS),
        world_action=dict(WORLD_ACTION),
    )
    bought = _buy(env, offer, key=f"mtr-buy-{uuid4()}")
    inst = bought["instance_id"]
    assert bought["status"] == "HELD"

    transferred = env.post(
        f"/news/inventory/{inst}/transfer",
        actor="alice",
        key=f"mtr-xfer-{uuid4()}",
        body={"to_user_id": env.actors["bob"], "price_cash": 2500.0},
    )
    assert transferred.status_code == 200, transferred.text
    assert env.cash("alice") == pytest.approx(100_000.0 - 1500.0 + 2500.0)
    assert env.cash("bob") == pytest.approx(100_000.0 - 2500.0)
    assert news_db.get_card_owner(bought["card_id"]) == env.actors["bob"]

    # The old owner can neither activate nor consume the pending right.
    alice_act = env.post(
        f"/news/inventory/{inst}/activate",
        actor="alice",
        key=f"mtr-aact-{uuid4()}",
        body={},
    )
    assert alice_act.status_code == 404, alice_act.text
    assert _count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == 0
    assert _count("SELECT COUNT(*) FROM rights") == 0

    # The new owner activates and receives the deferred credential and text.
    bob_act = env.post(
        f"/news/inventory/{inst}/activate",
        actor="bob",
        key=f"mtr-bact-{uuid4()}",
        body={},
    )
    assert bob_act.status_code == 200, bob_act.text
    act = bob_act.json()
    assert act["text"] == "transferable manual war card"
    assert act["credential_id"]
    cred = _credential_row(act["credential_id"])
    assert cred is not None and cred["holder_id"] == env.actors["bob"] and cred["status"] == "ACTIVE"
    assert [it["text"] for it in news_db.list_inbox(user_id=env.actors["bob"], limit=50)] == ["transferable manual war card"]
    assert news_db.list_inbox(user_id=env.actors["alice"], limit=50) == []

    # The old owner retains a history stub but no rights.
    stub = env.get(f"/news/inventory/{inst}", actor="alice")
    assert stub.status_code == 200, stub.text
    assert stub.json()["owned"] is False
    assert stub.json()["history_only"] is True
    assert stub.json()["text"] is None
    assert stub.json()["resale_allowed"] is False
    assert stub.json()["rights"]["intervene"] is False
    assert env.get("/news/inventory", actor="alice").json()["count"] == 0

    consumed = env.post(
        f"/news/inventory/{inst}/consume",
        actor="bob",
        key=f"mtr-consume-{uuid4()}",
        body={},
    )
    assert consumed.status_code == 200, consumed.text
    assert consumed.json()["world_effect"]["effect_ref"].endswith(inst)


# ---------------------------------------------------------------------------
# Resale: money + ownership + credential; history; new holder can resell
# ---------------------------------------------------------------------------


def test_resale_moves_money_ownership_and_credential_and_new_holder_can_resell(market_env: MarketEnv) -> None:
    env = market_env
    env.add_actor("low", cash=100.0)
    offer = _war_offer(env, price=2500.0, text="transferable war card")
    bought = _buy(env, offer, key=f"res-buy-{uuid4()}")
    inst = bought["instance_id"]
    card_id = bought["card_id"]
    credential_id = bought["credential_id"]
    assert env.cash("alice") == pytest.approx(97_500.0)

    # A bankrupt buyer cannot be paid into the deal; nothing moves.
    low_try = env.post(
        f"/news/inventory/{inst}/transfer",
        actor="alice",
        key=f"res-low-{uuid4()}",
        body={"to_user_id": env.actors["low"], "price_cash": 500.0},
    )
    assert low_try.status_code == 403, low_try.text
    assert "PLAYER_BANKRUPT" in low_try.json()["detail"]
    assert env.cash("alice") == pytest.approx(97_500.0)
    assert env.cash("low") == pytest.approx(100.0)
    assert news_db.get_card_owner(card_id) == env.actors["alice"]
    assert _credential_row(credential_id)["holder_id"] == env.actors["alice"]

    xfer_key = f"res-xfer-{uuid4()}"
    transfer = env.post(
        f"/news/inventory/{inst}/transfer",
        actor="alice",
        key=xfer_key,
        body={"to_user_id": env.actors["bob"], "price_cash": 4000.0},
    )
    assert transfer.status_code == 200, transfer.text
    xbody = transfer.json()
    assert xbody["from_user_id"] == env.actors["alice"]
    assert xbody["to_user_id"] == env.actors["bob"]
    assert xbody["price_cash"] == pytest.approx(4000.0)
    assert xbody["ownership"] == {"card_id": card_id, "owner_id": env.actors["bob"]}
    assert xbody["ledger_event_id"]

    # Money is conserved: +4000 seller, -4000 buyer, ledger pair sums to zero.
    assert env.cash("alice") == pytest.approx(97_500.0 + 4000.0)
    assert env.cash("bob") == pytest.approx(100_000.0 - 4000.0)
    assert env.cash("alice") + env.cash("bob") == pytest.approx(197_500.0)
    ledger_rows = db.get_connection().execute(
        "SELECT account_id, delta FROM ledger_entries WHERE event_id = ? AND asset_type = 'CASH' ORDER BY delta",
        (xbody["ledger_event_id"],),
    ).fetchall()
    assert sorted((str(r["account_id"]), float(r["delta"])) for r in ledger_rows) == sorted(
        [
            (env.actors["alice"], 4000.0),
            (env.actors["bob"], -4000.0),
        ]
    )
    assert sum(float(r["delta"]) for r in ledger_rows) == pytest.approx(0.0)

    # Card ownership and intervention credential both move to the buyer.
    assert news_db.get_card_owner(card_id) == env.actors["bob"]
    assert _credential_row(credential_id)["holder_id"] == env.actors["bob"]
    assert _credential_row(credential_id)["status"] == "ACTIVE"
    assert _credential_events(credential_id)[-1]["event_type"] == "TRANSFERRED"
    assert _count("SELECT COUNT(*) FROM news_ownership WHERE card_id = ?", (card_id,)) == 1

    # Same key replays the transfer; no second payment or ownership change.
    replay = env.post(
        f"/news/inventory/{inst}/transfer",
        actor="alice",
        key=xfer_key,
        body={"to_user_id": env.actors["bob"], "price_cash": 4000.0},
    )
    assert replay.status_code == 200, replay.text
    assert replay.headers.get("Idempotent-Replayed") == "true"
    assert replay.json() == xbody
    assert env.cash("alice") == pytest.approx(101_500.0)
    assert env.cash("bob") == pytest.approx(96_000.0)
    assert _count("SELECT COUNT(*) FROM news_inventory_events WHERE event_type = 'TRANSFERRED'") == 1

    # The original owner keeps the read history (inbox) but loses exclusive
    # ownership/resale/consume; the inventory no longer lists it as owned.
    alice_inbox = news_db.list_inbox(user_id=env.actors["alice"], limit=50)
    assert [it["text"] for it in alice_inbox] == ["transferable war card"]
    alice_inv = env.get("/news/inventory", actor="alice").json()
    assert alice_inv["count"] == 0
    alice_hist = env.get("/news/inventory", actor="alice", params={"include_history": "true"}).json()
    assert alice_hist["count"] == 0
    assert [h["instance_id"] for h in alice_hist["history"]] == [inst]
    assert alice_hist["history"][0]["resale_allowed"] is False
    stub = env.get(f"/news/inventory/{inst}", actor="alice").json()
    assert stub["owned"] is False and stub["history_only"] is True and stub["read_history_preserved"] is True
    assert stub["text"] is None and stub["resale_allowed"] is False
    assert stub["rights"] == {
        "hold": False,
        "resale": False,
        "cite": False,
        "verify": False,
        "disclose": False,
        "intervene": False,
        "activate": False,
        "intervention_kind": "WORLD_WAR_LAUNCH",
    }
    for path, body in (
        ("transfer", {"to_user_id": env.actors["carol"], "price_cash": 1.0}),
        ("consume", {}),
        ("destroy", {}),
        ("disclose", {}),
    ):
        resp = env.post(f"/news/inventory/{inst}/{path}", actor="alice", key=f"alice-{path}-{uuid4()}", body=body)
        assert resp.status_code == 404, (path, resp.text)
    # Alice can still read her own event history for the transferred holding.
    assert env.get(f"/news/inventory/{inst}/events", actor="alice").status_code == 200

    # The new holder sees the holding and can resell it again.
    bob_inv = env.get("/news/inventory", actor="bob").json()
    assert bob_inv["count"] == 1
    bob_item = bob_inv["items"][0]
    assert bob_item["owned"] is True
    assert bob_item["text"] == "transferable war card"
    assert bob_item["resale_allowed"] is True
    assert bob_item["intervene_allowed"] is True
    bob_verify = env.get(f"/news/inventory/{inst}/verify", actor="bob")
    assert bob_verify.status_code == 200 and bob_verify.json()["verified"] is True

    second = env.post(
        f"/news/inventory/{inst}/transfer",
        actor="bob",
        key=f"res-xfer2-{uuid4()}",
        body={"to_user_id": env.actors["carol"], "price_cash": 4500.0},
    )
    assert second.status_code == 200, second.text
    assert env.cash("bob") == pytest.approx(96_000.0 + 4500.0)
    assert env.cash("carol") == pytest.approx(100_000.0 - 4500.0)
    assert news_db.get_card_owner(card_id) == env.actors["carol"]
    assert _credential_row(credential_id)["holder_id"] == env.actors["carol"]
    assert env.get("/news/inventory", actor="bob").json()["count"] == 0
    assert env.get("/news/inventory", actor="carol").json()["items"][0]["text"] == "transferable war card"

    # The final holder consumes the credential; the earlier holders' history
    # stubs remain and no one can resell the consumed card.
    consumed = env.post(
        f"/news/inventory/{inst}/consume",
        actor="carol",
        key=f"res-consume-{uuid4()}",
        body={},
    )
    assert consumed.status_code == 200, consumed.text
    assert _credential_row(credential_id)["status"] == "USED"
    assert env.post(
        f"/news/inventory/{inst}/transfer",
        actor="carol",
        key=f"res-after-{uuid4()}",
        body={"to_user_id": env.actors["alice"], "price_cash": 100.0},
    ).status_code == 409
    assert env.cash("alice") == pytest.approx(101_500.0)
    assert env.cash("carol") == pytest.approx(95_500.0)


def test_resale_requires_right_and_rolls_back_on_failure(
    market_env: MarketEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = market_env
    # No resale right: the transfer is refused before any money moves.
    no_resale_offer = _war_offer(env, price=1100.0, text="not for resale", rights={**WAR_RIGHTS, "resale": False})
    no_resale = _buy(env, no_resale_offer, key=f"nr-buy-{uuid4()}")
    refused = env.post(
        f"/news/inventory/{no_resale['instance_id']}/transfer",
        actor="alice",
        key=f"nr-xfer-{uuid4()}",
        body={"to_user_id": env.actors["bob"], "price_cash": 100.0},
    )
    assert refused.status_code == 409, refused.text
    assert "RESALE_NOT_ALLOWED" in refused.json()["detail"]
    assert env.cash("alice") == pytest.approx(100_000.0 - 1100.0)
    assert news_db.get_card_owner(no_resale["card_id"]) == env.actors["alice"]

    # A failure after the cash move rolls back cash, ownership and credential.
    offer = _war_offer(env, price=2000.0, text="rollback resale")
    bought = _buy(env, offer, key=f"rb-buy-{uuid4()}")
    cash_before = env.cash("alice")
    bob_before = env.cash("bob")
    original_transfer = NewsService.transfer_ownership
    calls = {"n": 0}

    def _flaky_transfer(self, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ValueError("simulated ownership failure")
        return original_transfer(self, *args, **kwargs)

    monkeypatch.setattr(NewsService, "transfer_ownership", _flaky_transfer)
    key = f"rb-xfer-{uuid4()}"
    failed = env.post(
        f"/news/inventory/{bought['instance_id']}/transfer",
        actor="alice",
        key=key,
        body={"to_user_id": env.actors["bob"], "price_cash": 3300.0},
    )
    assert failed.status_code == 400, failed.text
    assert "simulated ownership failure" in failed.json()["detail"]
    assert env.cash("alice") == pytest.approx(cash_before)
    assert env.cash("bob") == pytest.approx(bob_before)
    assert news_db.get_card_owner(bought["card_id"]) == env.actors["alice"]
    assert _credential_row(bought["credential_id"])["holder_id"] == env.actors["alice"]
    assert _count("SELECT COUNT(*) FROM news_inventory_events WHERE event_type = 'TRANSFERRED'") == 0
    assert _count("SELECT COUNT(*) FROM news_market_receipts WHERE receipt_type = 'TRANSFER'") == 0
    assert _count("SELECT COUNT(*) FROM ledger_entries WHERE account_id = ?", (env.actors["alice"],)) == 2  # purchase + no resale yet

    # Same key succeeds after the transient failure.
    retried = env.post(
        f"/news/inventory/{bought['instance_id']}/transfer",
        actor="alice",
        key=key,
        body={"to_user_id": env.actors["bob"], "price_cash": 3300.0},
    )
    assert retried.status_code == 200, retried.text
    assert env.cash("alice") == pytest.approx(cash_before + 3300.0)
    assert env.cash("bob") == pytest.approx(bob_before - 3300.0)
    assert news_db.get_card_owner(bought["card_id"]) == env.actors["bob"]
    assert _credential_row(bought["credential_id"])["holder_id"] == env.actors["bob"]


# ---------------------------------------------------------------------------
# Destroy: traceable stub, credential cancelled, resale/consume blocked
# ---------------------------------------------------------------------------


def test_destroy_cancels_credential_and_leaves_traceable_stub(market_env: MarketEnv) -> None:
    env = market_env
    offer = _war_offer(env, price=1800.0, text="destroyable war card")
    bought = _buy(env, offer, key=f"des-buy-{uuid4()}")
    inst = bought["instance_id"]
    credential_id = bought["credential_id"]
    assert _credential_row(credential_id)["status"] == "ACTIVE"

    key = f"des-key-{uuid4()}"
    destroyed = env.post(
        f"/news/inventory/{inst}/destroy",
        actor="alice",
        key=key,
        body={"reason": "anti-war display"},
    )
    assert destroyed.status_code == 200, destroyed.text
    dbody = destroyed.json()
    assert dbody["status"] == "DESTROYED"
    assert dbody["resale_allowed"] is False
    assert dbody["intervention_voided"] is True
    assert dbody["receipt_id"]
    assert _credential_row(credential_id)["status"] == "CANCELLED"
    assert _credential_events(credential_id)[-1]["event_type"] == "CANCELLED"

    # The holding stays visible as a traceable stub; text/ownership for reading remain.
    inv = env.get("/news/inventory", actor="alice").json()["items"]
    assert len(inv) == 1
    item = inv[0]
    assert item["status"] == "DESTROYED"
    assert item["resale_allowed"] is False
    assert item["intervene_allowed"] is False
    assert item["activate_allowed"] is False
    assert item["text"] == "destroyable war card"
    assert news_db.get_card_owner(bought["card_id"]) == env.actors["alice"]

    # Replay works; a fresh key sees ALREADY_DESTROYED; no resale/consume/activate.
    replay = env.post(f"/news/inventory/{inst}/destroy", actor="alice", key=key, body={"reason": "anti-war display"})
    assert replay.status_code == 200 and replay.headers.get("Idempotent-Replayed") == "true"
    assert replay.json() == dbody
    again = env.post(f"/news/inventory/{inst}/destroy", actor="alice", key=f"des2-{uuid4()}", body={})
    assert again.status_code == 409 and "ALREADY_DESTROYED" in again.json()["detail"]
    for path, body, code in (
        ("transfer", {"to_user_id": env.actors["bob"], "price_cash": 100.0}, "RESALE_NOT_ALLOWED"),
        ("consume", {}, "INSTANCE_DESTROYED"),
    ):
        resp = env.post(f"/news/inventory/{inst}/{path}", actor="alice", key=f"des-{path}-{uuid4()}", body=body)
        assert resp.status_code == 409, (path, resp.text)
        assert code in resp.json()["detail"]
    assert env.cash("alice") == pytest.approx(100_000.0 - 1800.0)
    assert env.cash("bob") == pytest.approx(100_000.0)
    assert _count("SELECT COUNT(*) FROM news_inventory_events WHERE event_type = 'DESTROYED'") == 1
    assert _count("SELECT COUNT(*) FROM news_market_receipts WHERE receipt_type = 'DESTROY'") == 1
    history = env.get(f"/news/inventory/{inst}/events", actor="alice").json()
    assert [e["event_type"] for e in history["events"]] == ["INSTANCE_CREATED", "DESTROYED"]
    receipt = env.get(f"/news/inventory/receipts/{dbody['receipt_id']}", actor="alice")
    assert receipt.status_code == 200
    assert receipt.json()["receipt_type"] == "DESTROY"
    assert receipt.json()["payload"]["intervention_voided"] is True


# ---------------------------------------------------------------------------
# Independent inventory query beyond the 50-item inbox window
# ---------------------------------------------------------------------------


def test_inventory_finds_holdings_beyond_50_item_inbox_window_and_unactivated_manual(market_env: MarketEnv) -> None:
    env = market_env
    immediate_offer = env.create_offer(
        kind="RUMOR",
        price_cash=1000.0,
        delivery_mode="IMMEDIATE",
        text_template="window immediate content",
        description="window immediate content",
    )
    manual_offer = env.create_offer(
        kind="RUMOR",
        price_cash=1100.0,
        delivery_mode="MANUAL",
        text_template="window manual content",
        description="window manual content",
    )
    immediate = _buy(env, immediate_offer, key=f"win-imm-{uuid4()}")
    manual = _buy(env, manual_offer, key=f"win-man-{uuid4()}")
    assert immediate["variant_id"] and manual["variant_id"] is None

    # Push 60 later deliveries into the buyer's inbox through the real service.
    news = env.news_service()
    card_id, _ = news.create_card(
        kind="RUMOR",
        image_anchor_id=None,
        image_uri=None,
        truth_payload={"noise": True},
        symbols=[],
        tags=["noise"],
        actor_id="system",
    )
    for i in range(60):
        variant_id, _ = news.emit_variant(card_id=card_id, author_id="system", text=f"noise {i}")
        delivery_id, _ = news.deliver_variant(
            variant_id=variant_id,
            to_player_id=env.actors["alice"],
            from_actor_id="system",
            visibility_level="NORMAL",
            delivery_reason="SOCIAL_PROPAGATION",
        )
        assert delivery_id

    inbox = news_db.list_inbox(user_id=env.actors["alice"], limit=50)
    assert len(inbox) == 50
    assert all(it["text"].startswith("noise ") for it in inbox)
    assert all(it["text"] not in {"window immediate content", "window manual content"} for it in inbox)

    # The independent inventory still lists both holdings, including the MANUAL
    # one whose text has not been delivered yet.
    inv = env.get("/news/inventory", actor="alice")
    assert inv.status_code == 200, inv.text
    items = inv.json()["items"]
    assert len(items) == 2
    by_id = {it["instance_id"]: it for it in items}
    assert by_id[immediate["instance_id"]]["text"] == "window immediate content"
    assert by_id[immediate["instance_id"]]["status"] == "ACTIVE"
    assert by_id[manual["instance_id"]]["text"] is None
    assert by_id[manual["instance_id"]]["status"] == "HELD"
    assert by_id[manual["instance_id"]]["delivery_state"] == "PENDING"
    assert by_id[manual["instance_id"]]["activate_allowed"] is True
    assert inv.json()["window_independent"] is True
    # Receipts remain verifiable independently of the inbox window.
    assert env.get(f"/news/inventory/receipts/{immediate['receipt_id']}", actor="alice").status_code == 200
    assert env.get(f"/news/inventory/receipts/{manual['receipt_id']}", actor="alice").status_code == 200


# ---------------------------------------------------------------------------
# Copied text is not an instance, right or credential
# ---------------------------------------------------------------------------


def test_copying_news_text_does_not_copy_instance_rights_or_credential(market_env: MarketEnv) -> None:
    env = market_env
    offer = _war_offer(env, price=2600.0, text="copy-sensitive war dispatch")
    bought = _buy(env, offer, key=f"copy-buy-{uuid4()}")
    inst = bought["instance_id"]
    credential_id = bought["credential_id"]
    news = env.news_service()

    # Bob copies the exact text into an ordinary new card/variant and receives it.
    copy_card_id, _ = news.create_card(
        kind="RUMOR",
        image_anchor_id=None,
        image_uri=None,
        truth_payload={"copied_from": bought["card_id"]},
        symbols=[],
        tags=["copy"],
        actor_id=env.actors["bob"],
    )
    copy_variant_id, _ = news.emit_variant(
        card_id=copy_card_id,
        author_id=env.actors["bob"],
        text="copy-sensitive war dispatch",
    )
    news.deliver_variant(
        variant_id=copy_variant_id,
        to_player_id=env.actors["bob"],
        from_actor_id=env.actors["bob"],
        visibility_level="NORMAL",
        delivery_reason="PURCHASED",
    )
    assert [it["text"] for it in news_db.list_inbox(user_id=env.actors["bob"], limit=50)] == [
        "copy-sensitive war dispatch"
    ]

    # The copy creates no inventory instance, no credential and no rights.
    assert env.get("/news/inventory", actor="bob").json()["count"] == 0
    assert _count("SELECT COUNT(*) FROM news_inventory_instances") == 1
    assert _count("SELECT COUNT(*) FROM rights") == 1
    assert _count("SELECT COUNT(*) FROM news_inventory_instances WHERE card_id = ?", (copy_card_id,)) == 0
    assert _credential_row(credential_id)["holder_id"] == env.actors["alice"]

    # Bob cannot operate Alice's holding or turn his copy into its instance id.
    for path, body in (
        ("consume", {}),
        ("transfer", {"to_user_id": env.actors["carol"], "price_cash": 1.0}),
        ("destroy", {}),
        ("disclose", {}),
        ("activate", {}),
    ):
        resp = env.post(f"/news/inventory/{inst}/{path}", actor="bob", key=f"copy-{path}-{uuid4()}", body=body)
        assert resp.status_code == 404, (path, resp.text)
    assert env.get(f"/news/inventory/{inst}", actor="bob").status_code == 404
    assert env.get(f"/news/inventory/{inst}/verify", actor="bob").status_code == 404
    # Using the copied card id as an instance id also finds nothing.
    assert env.post(f"/news/inventory/{copy_card_id}/consume", actor="bob", key=f"copy-id-{uuid4()}", body={}).status_code == 404

    # The original holder's right is untouched and still single-use.
    assert _credential_row(credential_id)["status"] == "ACTIVE"
    consumed = env.post(f"/news/inventory/{inst}/consume", actor="alice", key=f"copy-consume-{uuid4()}", body={})
    assert consumed.status_code == 200, consumed.text
    assert consumed.json()["world_effect"]["effect_ref"].endswith(inst)
    assert _credential_row(credential_id)["status"] == "USED"
    assert _count("SELECT COUNT(*) FROM right_events WHERE event_type = 'USED'") == 1


# ---------------------------------------------------------------------------
# Verify / disclose rights, receipt access
# ---------------------------------------------------------------------------


def test_verify_and_disclose_rights_are_separate_and_receipts_are_private_to_parties(market_env: MarketEnv) -> None:
    env = market_env
    offer = env.create_offer(
        kind="RUMOR",
        price_cash=800.0,
        delivery_mode="IMMEDIATE",
        text_template="disclosable research note",
        description="disclosable research note",
        rights={"hold": True, "resale": True, "cite": True, "verify": True, "disclose": True},
    )
    no_disclose_offer = env.create_offer(
        kind="RUMOR",
        price_cash=700.0,
        delivery_mode="IMMEDIATE",
        text_template="personal research note",
        description="personal research note",
        rights={"hold": True, "resale": True, "cite": True, "verify": True, "disclose": False},
    )
    bought = _buy(env, offer, key=f"disc-buy-{uuid4()}")
    private = _buy(env, no_disclose_offer, key=f"priv-buy-{uuid4()}")
    inst = bought["instance_id"]
    priv_inst = private["instance_id"]

    # Verify: holder-only, does not consume or copy rights; includes a citation.
    verified = env.get(f"/news/inventory/{inst}/verify", actor="alice")
    assert verified.status_code == 200, verified.text
    vbody = verified.json()
    assert vbody["verified"] is True
    assert vbody["card_present"] and vbody["variant_present"] and vbody["ownership_matches"]
    assert vbody["delivered_text_hash"]
    assert vbody["citation"]["instance_id"] == inst
    assert vbody["citation"]["variant_id"] == bought["variant_id"]
    assert vbody["rights"]["resale"] is True and vbody["rights"]["disclose"] is True
    # Non-owner cannot verify.
    assert env.get(f"/news/inventory/{inst}/verify", actor="bob").status_code == 404
    assert env.get(f"/news/inventory/{inst}", actor="bob").status_code == 404

    # Disclose: requires the disclosure right; default offer has none.
    denied = env.post(
        f"/news/inventory/{priv_inst}/disclose",
        actor="alice",
        key=f"priv-disclose-{uuid4()}",
        body={"scope": "PUBLIC"},
    )
    assert denied.status_code == 403, denied.text
    assert "DISCLOSE_NOT_ALLOWED" in denied.json()["detail"]
    assert _count("SELECT COUNT(*) FROM news_market_receipts WHERE receipt_type = 'DISCLOSE'") == 0

    disclosed = env.post(
        f"/news/inventory/{inst}/disclose",
        actor="alice",
        key=f"disc-key-{uuid4()}",
        body={"scope": "PUBLIC"},
    )
    assert disclosed.status_code == 200, disclosed.text
    dbody = disclosed.json()
    assert dbody["scope"] == "PUBLIC"
    assert dbody["text"] == "disclosable research note"
    assert dbody["delivered_text_hash"] == vbody["delivered_text_hash"]
    assert dbody["disclosure_id"] == dbody["receipt_id"]
    assert "does not copy" in dbody["notice"]
    # Disclosure does not consume or move the holding's resale/intervention state.
    after = env.get("/news/inventory", actor="alice").json()["items"]
    by_id = {it["instance_id"]: it for it in after}
    assert by_id[inst]["status"] == "ACTIVE"
    assert by_id[inst]["resale_allowed"] is True
    assert by_id[inst]["rights"]["disclose"] is True
    assert _count("SELECT COUNT(*) FROM news_market_receipts WHERE receipt_type = 'DISCLOSE'") == 1
    assert _count("SELECT COUNT(*) FROM news_inventory_events WHERE event_type = 'DISCLOSED'") == 1
    assert _count("SELECT COUNT(*) FROM news_inventory_instances") == 2

    # Receipts: buyer can verify the purchase; an unrelated player cannot.
    purchase_receipt = env.get(f"/news/inventory/receipts/{bought['receipt_id']}", actor="alice")
    assert purchase_receipt.status_code == 200
    rbody = purchase_receipt.json()
    assert rbody["receipt_type"] == "PURCHASE"
    assert rbody["verified"] is True
    assert rbody["payload"]["price_cash"] == pytest.approx(800.0)
    assert rbody["payload"]["offer_id"] == offer["offer_id"]
    assert rbody["payload"]["instance_id"] == inst
    assert env.get(f"/news/inventory/receipts/{bought['receipt_id']}", actor="bob").status_code == 404
    assert env.get(f"/news/inventory/receipts/{dbody['receipt_id']}", actor="bob").status_code == 404
    assert env.get(f"/news/inventory/receipts/{dbody['receipt_id']}", actor="alice").status_code == 200


# ---------------------------------------------------------------------------
# World hook boundary (D-side) vs news tamper boundary
# ---------------------------------------------------------------------------


def test_configured_consume_writes_real_world_history_without_rewriting_news(
    market_env: MarketEnv,
) -> None:
    """The formal consume path executes the trusted offer world_action.

    The purchased card's own text/version is never rewritten; instead real
    world facts, a plot instance and the configured publication are written.
    Two independent holdings produce distinct occurrences (#1/#2, aftermath).
    """
    env = market_env
    first_offer = _war_offer(env, price=1200.0, text="hook war card one")
    second_offer = _war_offer(env, price=1300.0, text="hook war card two")
    first = _buy(env, first_offer, key=f"hook1-{uuid4()}")
    second = _buy(env, second_offer, key=f"hook2-{uuid4()}")
    variants_of_first = _count(
        "SELECT COUNT(*) FROM news WHERE card_id = ? AND variant_id IS NOT NULL",
        (first["card_id"],),
    )
    variants_of_second = _count(
        "SELECT COUNT(*) FROM news WHERE card_id = ? AND variant_id IS NOT NULL",
        (second["card_id"],),
    )

    inventory = env.inventory_service()
    result = inventory.consume_intervention(env.actors["alice"], first["instance_id"])
    effect = result["world_effect"]
    assert effect["status"] == "EXECUTED"
    assert effect["simulated"] is False
    assert effect["executed"] is True
    assert effect["action"] == "WORLD_WAR_LAUNCH"
    assert effect["effect_ref"] == f"world:WORLD_WAR_LAUNCH:{first['instance_id']}"
    assert effect["occurred_fact_key"] == "world:war:1:began"
    assert effect["plot_instance_id"] == "world-war#1"
    assert effect["aftermath_of"] is None
    assert effect["publication"]["card_id"]
    assert _credential_row(first["credential_id"])["status"] == "USED"
    assert _credential_row(second["credential_id"])["status"] == "ACTIVE"

    # Real world history was written; the purchased news cards were not tampered
    # with (no extra version of the bought card) and the second card is untouched.
    assert _count(
        "SELECT COUNT(*) FROM world_fact_records WHERE fact_key = 'world:war:1:began' AND status = 'OCCURRED'"
    ) == 1
    assert _count(
        "SELECT COUNT(*) FROM world_plot_instances WHERE instance_id = 'world-war#1'"
    ) == 1
    assert _count(
        "SELECT COUNT(*) FROM world_fact_publications WHERE fact_key = 'world:war:1:began'"
    ) == 1
    assert _count(
        "SELECT COUNT(*) FROM news WHERE card_id = ? AND variant_id IS NOT NULL",
        (first["card_id"],),
    ) == variants_of_first == 1
    assert _count(
        "SELECT COUNT(*) FROM news WHERE card_id = ? AND variant_id IS NOT NULL",
        (second["card_id"],),
    ) == variants_of_second == 1

    # The second holding executes its own occurrence and observes the first.
    second_result = inventory.consume_intervention(env.actors["alice"], second["instance_id"])
    second_effect = second_result["world_effect"]
    assert second_effect["status"] == "EXECUTED"
    assert second_effect["simulated"] is False
    assert second_effect["occurred_fact_key"] == "world:war:2:began"
    assert second_effect["plot_instance_id"] == "world-war#2"
    assert second_effect["aftermath_of"] == "world-war#1"
    assert second_effect["effect_ref"].endswith(second["instance_id"])
    assert _credential_row(second["credential_id"])["status"] == "USED"
    assert _count("SELECT COUNT(*) FROM world_fact_records WHERE status = 'OCCURRED'") == 2
    assert _count("SELECT COUNT(*) FROM world_plot_instances") == 2

    # A direct service retry of the consumed instance is refused; no new effect.
    with pytest.raises(Exception) as excinfo:
        inventory.consume_intervention(env.actors["alice"], first["instance_id"])
    assert "INTERVENTION_ALREADY_CONSUMED" in str(excinfo.value)
    assert _count("SELECT COUNT(*) FROM world_fact_records WHERE status = 'OCCURRED'") == 2
    assert _count("SELECT COUNT(*) FROM world_plot_instances") == 2


def test_unconfigured_holding_fails_explicitly_without_fake_executed_receipt(
    market_env: MarketEnv,
) -> None:
    """An intervention right without authored trusted config is not simulated."""
    env = market_env
    offer = env.create_offer(
        kind="WORLD_EVENT",
        price_cash=1900.0,
        delivery_mode="IMMEDIATE",
        text_template="unconfigured world war card",
        description="unconfigured world war card",
        tags=["war"],
        rights=dict(WAR_RIGHTS),
    )
    bought = _buy(env, offer, key=f"unconf-buy-{uuid4()}")
    resp = env.post(
        f"/news/inventory/{bought['instance_id']}/consume",
        actor="alice",
        key=f"unconf-consume-{uuid4()}",
        body={},
    )
    assert resp.status_code == 409, resp.text
    assert "WORLD_ACTION_NOT_CONFIGURED" in resp.json()["detail"]
    assert "simulated" not in resp.json()
    assert _credential_row(bought["credential_id"])["status"] == "ACTIVE"
    assert _count("SELECT COUNT(*) FROM world_fact_records") == 0
    assert _count("SELECT COUNT(*) FROM world_plot_instances") == 0
    assert _count("SELECT COUNT(*) FROM world_fact_publications") == 0
    assert _count("SELECT COUNT(*) FROM news_inventory_events WHERE event_type = 'CONSUMED'") == 0
    assert _count("SELECT COUNT(*) FROM news_market_receipts WHERE receipt_type = 'CONSUME'") == 0
