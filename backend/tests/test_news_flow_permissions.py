"""Independent permission / leakage audit for the M3 player news-economy routes.

These tests use the real FastAPI app, the real ``AuthzMiddleware``, real
``/auth/claim`` tokens, isolated temporary room databases and strict auth
(``IF_AUTH_REQUIRED=1``).  New-route evidence explicitly runs in ``timed`` mode
and asserts the resolved timing mode; no test-only bypass flags are used.

Scope of this file (M3 economy API landed first):
* actor derivation from a signed room token on promotion/suppression quote,
  accept and read routes; anonymous / forged / cross-room / spoofed identities;
* owner-scoped reads and redaction of recipient lists, blocked counterparties
  and hidden same-source branches;
* no existence oracle for unreadable vs missing variants/sources;
* the old operator routes (``/news/suppress``) remain admin-only and are not a
  player economy backdoor.

Viral forwarding and observer-history route audits are appended when those
routers land; the shared fixture below already isolates real rooms/tokens.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from news_economy_support import (  # noqa: E402
    balance_summary,
    cash,
    count_rows,
    create_root_news,
    deliver,
)
from news_time_legacy import assert_timing_mode  # noqa: E402

from ifrontier.app import room_engine  # noqa: E402
from ifrontier.app.main import app as main_app  # noqa: E402
from ifrontier.app.room_meta import RoomGameSettings, create_or_update_room_meta  # noqa: E402
from ifrontier.infra.sqlite import db  # noqa: E402
from ifrontier.infra.sqlite import news as news_db  # noqa: E402
from ifrontier.infra.sqlite import news_delivery as nd_db  # noqa: E402
from ifrontier.infra.sqlite import news_economy as econ_db  # noqa: E402
from ifrontier.infra.sqlite import news_flow as flow_db  # noqa: E402
from ifrontier.infra.sqlite import news_time as time_db  # noqa: E402
from ifrontier.infra.sqlite import schema  # noqa: E402
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var  # noqa: E402
from ifrontier.infra.sqlite.event_store import SqliteEventStore  # noqa: E402
from ifrontier.infra.sqlite.ledger import create_account  # noqa: E402
from ifrontier.services.news import NewsService  # noqa: E402

NOW = datetime(2026, 12, 19, 9, 0, 0, tzinfo=timezone.utc)
ADMIN_TOKEN = f"news-perm-admin-{uuid4().hex}"
ACTORS = ("user:alice", "user:bob", "user:carol", "user:dave")
INITIAL_CASH = 10_000.0


@pytest.fixture
def flow_env(tmp_path, monkeypatch):
    room = f"news-perm-{uuid4().hex[:10]}"
    monkeypatch.setattr(db, "_get_db_path", lambda rid: tmp_path / f"{rid}.db")
    monkeypatch.setattr(room_engine.room_manager, "is_room_active", lambda rid: True)
    monkeypatch.setattr(room_engine.room_manager, "get_room_engine", lambda rid: None)
    monkeypatch.setenv("IF_ROOM_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("IF_GLOBAL_STUDIO_DB", str(tmp_path / "global_studio.db"))
    monkeypatch.setenv("IF_AUTH_REQUIRED", "1")
    monkeypatch.setenv("IF_AUTH_SECRET", f"news-perm-secret-{uuid4().hex}")
    monkeypatch.setenv("IF_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.delenv("IF_AUTH_TTL_SECONDS", raising=False)
    monkeypatch.setenv("IF_GAME_TIME_ENABLED", "0")
    monkeypatch.setenv("IF_GAME_EPOCH_UTC", NOW.isoformat())
    monkeypatch.setenv("IF_GAME_NOW_UTC", NOW.isoformat())
    # The new routes are audited under the production default (timed), never
    # under a legacy pin.  Assert it so a silent fixture change cannot weaken
    # the evidence.
    monkeypatch.setenv("IF_NEWS_TIMING_MODE", "timed")
    assert_timing_mode("timed")

    room_token = room_id_var.set(room)
    try:
        schema.init_schema()
        nd_db.ensure_schema()
        econ_db.ensure_schema()
        econ_db.ensure_system_accounts()
        flow_db.ensure_schema()
        time_db.ensure_schema()
        for actor in ACTORS:
            create_account(actor, owner_type="user", initial_cash=INITIAL_CASH)
            news_db.create_user(actor)
        create_or_update_room_meta(
            room,
            "host",
            name="news permission audit room",
            game_settings=RoomGameSettings(),
        )
    finally:
        room_id_var.reset(room_token)

    client = TestClient(main_app)
    base_headers = {"X-Room-Id": room}
    tokens: dict[str, str] = {}

    def claim(actor: str, *, room_id: str | None = None) -> str:
        target_room = room_id or room
        resp = client.post(
            "/auth/claim",
            json={"actor_id": actor},
            headers={"X-Room-Id": target_room},
        )
        assert resp.status_code == 200, resp.text
        return str(resp.json()["token"])

    for actor in ACTORS:
        tokens[actor] = claim(actor)

    def cross_room(actor: str) -> tuple[str, str]:
        """Mint a real token for another isolated room (for replay tests)."""
        other_room = f"news-perm-other-{uuid4().hex[:8]}"
        other_token = room_id_var.set(other_room)
        try:
            schema.init_schema()
            create_account(actor, owner_type="user", initial_cash=INITIAL_CASH)
        finally:
            room_id_var.reset(other_token)
        return other_room, claim(actor, room_id=other_room)

    def auth(actor: str, *, key: str | None = None) -> dict[str, str]:
        headers = {**base_headers, "X-Player-Token": tokens[actor]}
        if key is not None:
            headers["Idempotency-Key"] = key
        return headers

    def admin() -> dict[str, str]:
        return {**base_headers, "X-Admin-Token": ADMIN_TOKEN}

    def set_now(when) -> datetime:
        dt = when if isinstance(when, datetime) else datetime.fromisoformat(str(when).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt = dt.astimezone(timezone.utc)
        monkeypatch.setenv("IF_GAME_NOW_UTC", dt.isoformat())
        return dt

    def service() -> NewsService:
        return NewsService(SqliteEventStore())

    def post(path: str, body: dict, *, actor: str | None = None, headers: dict | None = None):
        hdrs = dict(headers or {})
        if actor is not None:
            hdrs.update(auth(actor))
        else:
            hdrs.setdefault("X-Room-Id", room)
        return client.post(path, json=body, headers=hdrs)

    def get(path: str, *, actor: str | None = None, headers: dict | None = None, params=None):
        hdrs = dict(headers or {})
        if actor is not None:
            hdrs.update(auth(actor))
        else:
            hdrs.setdefault("X-Room-Id", room)
        return client.get(path, headers=hdrs, params=params)

    env = SimpleNamespace(
        room=room,
        client=client,
        base_headers=base_headers,
        tokens=tokens,
        auth=auth,
        admin=admin,
        claim=claim,
        cross_room=cross_room,
        set_now=set_now,
        post=post,
        get=get,
        service=service,
        cash=cash,
        count_rows=count_rows,
        balance_summary=balance_summary,
        create_root_news=create_root_news,
        deliver=deliver,
        room_token=room_id_var.set(room),
    )
    try:
        yield env
    finally:
        try:
            client.close()
        finally:
            close_connection(room)
            room_id_var.reset(env.room_token)


def _root_for(env: SimpleNamespace, owner: str, text: str, *, deliver_to=()) -> tuple[str, str]:
    svc = env.service()
    card_id, root_id = create_root_news(
        svc, owner=owner, text=text, deliver_to=deliver_to
    )
    return card_id, root_id


def test_economy_routes_reject_anonymous_forged_cross_room_and_spoofed_identity(flow_env):
    env = flow_env
    alice_private = _root_for(env, "user:alice", "ALICE-PRIVATE-ROOT")[1]

    body = {"variant_id": alice_private, "recipient_ids": ["user:bob"]}
    quote_path = "/news/economy/promotions/quote"

    # 1) Anonymous and forged tokens are rejected before any quote row exists.
    anon = env.post(quote_path, body)
    assert anon.status_code == 401, anon.text
    forged = env.post(quote_path, body, headers={"X-Room-Id": env.room, "X-Player-Token": "forged-token"})
    assert forged.status_code == 401, forged.text
    assert env.count_rows("SELECT COUNT(*) FROM news_economy_quotes") == 0
    assert env.count_rows("SELECT COUNT(*) FROM news_economy_promotions") == 0

    # 2) A token minted for another room cannot be replayed against this room.
    other_room, other_token = env.cross_room("user:alice")
    cross = env.post(
        quote_path,
        body,
        headers={"X-Room-Id": env.room, "X-Player-Token": other_token},
    )
    assert cross.status_code == 401, cross.text
    assert env.count_rows("SELECT COUNT(*) FROM news_economy_quotes") == 0

    # 3) Body identity is always bound to the token: alice cannot act as bob,
    #    on quote or accept, even for a variant she can read.
    spoof_quote = env.post(
        quote_path,
        {**body, "from_actor_id": "user:bob"},
        actor="user:alice",
    )
    assert spoof_quote.status_code == 403, spoof_quote.text
    spoof_quote_alt = env.post(
        quote_path,
        {**body, "actor_id": "user:bob"},
        actor="user:alice",
    )
    assert spoof_quote_alt.status_code == 403, spoof_quote_alt.text
    spoof_accept = env.post(
        "/news/economy/promotions",
        {**body, "from_actor_id": "user:bob", "request_id": f"spoof-{uuid4()}"},
        actor="user:alice",
    )
    assert spoof_accept.status_code == 403, spoof_accept.text
    assert env.count_rows("SELECT COUNT(*) FROM news_economy_quotes") == 0
    assert env.count_rows("SELECT COUNT(*) FROM news_economy_promotions") == 0
    assert env.cash("user:alice") == pytest.approx(INITIAL_CASH)

    # 4) Query identity on reads is bound to the token as well.
    quote = env.post(quote_path, body, actor="user:alice")
    assert quote.status_code == 200, quote.text
    promo = env.post(
        "/news/economy/promotions",
        {**body, "quote_id": quote.json()["quote_id"], "request_id": f"promo-{uuid4()}"},
        actor="user:alice",
    )
    assert promo.status_code == 200, promo.text
    promotion_id = promo.json()["promotion_id"]
    spoof_get = env.get(
        f"/news/economy/promotions/{promotion_id}",
        actor="user:alice",
        params={"player_id": "user:bob"},
    )
    assert spoof_get.status_code == 403, spoof_get.text

    # 5) An admin token is not a player token and cannot impersonate a player
    #    on the new player route (it is also not an operator bypass here).
    admin_only = env.post(
        quote_path,
        body,
        headers={**env.base_headers, "X-Admin-Token": ADMIN_TOKEN},
    )
    assert admin_only.status_code == 401, admin_only.text

    # 6) The authenticated player may still read their own promotion.
    own = env.get(f"/news/economy/promotions/{promotion_id}", actor="user:alice")
    assert own.status_code == 200, own.text
    # The `/api/` compatibility prefix must not bypass authz for an anonymous
    # caller (middleware normalizes the path before route handling).
    prefixed = env.post("/api" + quote_path, body)
    assert prefixed.status_code == 401, prefixed.text


def test_promotion_quote_and_read_do_not_expose_recipients_or_foreign_followers(flow_env):
    env = flow_env
    card_id, alice_root = _root_for(env, "user:alice", "ALICE-PROMO-ROOT")
    # Alice follows bob/carol; the quote/read must expose only counts, never
    # the follower list or recipient identifiers.
    news_db.follow("user:bob", "user:alice")
    news_db.follow("user:carol", "user:alice")

    quote = env.post(
        "/news/economy/promotions/quote",
        {"variant_id": alice_root, "audience": {"mode": "followers"}},
        actor="user:alice",
    )
    assert quote.status_code == 200, quote.text
    qbody = quote.json()
    qtext = json.dumps(qbody, ensure_ascii=False, sort_keys=True)
    assert qbody["recipient_count"] == 2
    assert "recipient_ids" not in qbody
    assert "user:bob" not in qtext and "user:carol" not in qtext
    # No money moves on a quote.
    assert env.cash("user:alice") == pytest.approx(INITIAL_CASH)
    assert env.balance_summary()["escrow"] == 0.0

    accept = env.post(
        "/news/economy/promotions",
        {
            "variant_id": alice_root,
            "audience": {"mode": "followers"},
            "quote_id": qbody["quote_id"],
            "request_id": f"followers-{uuid4()}",
        },
        actor="user:alice",
    )
    assert accept.status_code == 200, accept.text
    promotion_id = accept.json()["promotion_id"]
    atext = json.dumps(accept.json(), ensure_ascii=False, sort_keys=True)
    assert "user:bob" not in atext and "user:carol" not in atext
    assert "recipient_ids" not in atext

    read = env.get(f"/news/economy/promotions/{promotion_id}", actor="user:alice")
    assert read.status_code == 200, read.text
    rbody = read.json()
    rtext = json.dumps(rbody, ensure_ascii=False, sort_keys=True)
    assert rbody["audience_mode"] == "followers"
    assert rbody["recipient_count"] == 2
    assert "user:bob" not in rtext and "user:carol" not in rtext
    assert "recipient_ids" not in rtext
    assert "audit" not in rtext.lower()
    # The quote/accept/read never disclose other players' account or receipt
    # rows; only the payer's own actor id appears.
    assert "user:alice" in rtext
    assert env.count_rows(
        "SELECT COUNT(*) FROM news_economy_opportunities WHERE promotion_id = ?",
        (promotion_id,),
    ) == 2


def test_promotion_read_is_owner_scoped_and_missing_ids_do_not_oracle(flow_env):
    env = flow_env
    alice_root = _root_for(env, "user:alice", "ALICE-OWNERSHIP-ROOT")[1]
    quote = env.post(
        "/news/economy/promotions/quote",
        {"variant_id": alice_root, "recipient_ids": ["user:bob", "user:carol"]},
        actor="user:alice",
    )
    assert quote.status_code == 200, quote.text
    accept = env.post(
        "/news/economy/promotions",
        {
            "variant_id": alice_root,
            "recipient_ids": ["user:bob", "user:carol"],
            "quote_id": quote.json()["quote_id"],
            "request_id": f"owner-{uuid4()}",
        },
        actor="user:alice",
    )
    assert accept.status_code == 200, accept.text
    promotion_id = accept.json()["promotion_id"]

    # A different player receives the same generic 404 as for a missing id.
    other = env.get(f"/news/economy/promotions/{promotion_id}", actor="user:bob")
    missing = env.get("/news/economy/promotions/neq_missing_for_audit", actor="user:bob")
    assert other.status_code == 404, other.text
    assert missing.status_code == 404, missing.text
    assert other.json() == missing.json()
    assert "user:alice" not in other.text

    # owner via token succeeds; another room's token cannot read it.
    own = env.get(f"/news/economy/promotions/{promotion_id}", actor="user:alice")
    assert own.status_code == 200, own.text
    other_room, other_token = env.cross_room("user:alice")
    cross = env.get(
        f"/news/economy/promotions/{promotion_id}",
        headers={"X-Room-Id": env.room, "X-Player-Token": other_token},
    )
    assert cross.status_code == 401, cross.text
    assert "user:bob" not in own.text and "user:carol" not in own.text


def test_suppression_quote_and_read_hide_hidden_branches_and_counterparties(flow_env):
    env = flow_env
    svc = env.service()
    # Bob owns the source; only the delivered root is visible to Alice.  Bob
    # keeps a private second branch under the same source card.  Alice may buy
    # source suppression after reading her copy, but neither the quote nor the
    # suppression read may list Bob's unseen branch.
    card_id, visible_root = create_root_news(
        svc,
        owner="user:bob",
        text="BOB-PUBLIC-ROOT",
        deliver_to=["user:alice"],
    )
    hidden_branch, _ = svc.emit_variant(
        card_id=card_id,
        author_id="user:bob",
        text="BOB-HIDDEN-BRANCH-MARKER",
    )

    quote = env.post(
        "/news/economy/suppressions/quote",
        {
            "scope": "SOURCE",
            "target_variant_id": visible_root,
            "budget_cash": 10.0,
            "ttl_seconds": 120,
        },
        actor="user:alice",
    )
    assert quote.status_code == 200, quote.text
    qbody = quote.json()
    qtext = json.dumps(qbody, ensure_ascii=False, sort_keys=True)
    assert qbody["source_group"] == card_id
    assert qbody["buyer_id"] == "user:alice"
    assert hidden_branch not in qtext
    assert "BOB-HIDDEN-BRANCH-MARKER" not in qtext
    assert "user:bob" not in qtext

    accept = env.post(
        "/news/economy/suppressions",
        {
            "scope": "SOURCE",
            "target_variant_id": visible_root,
            "budget_cash": 10.0,
            "ttl_seconds": 120,
            "quote_id": qbody["quote_id"],
            "request_id": f"suppress-{uuid4()}",
        },
        actor="user:alice",
    )
    assert accept.status_code == 200, accept.text
    suppression_id = accept.json()["suppression_id"]

    read = env.get(
        f"/news/economy/suppressions/{suppression_id}", actor="user:alice"
    )
    assert read.status_code == 200, read.text
    rtext = json.dumps(read.json(), ensure_ascii=False, sort_keys=True)
    assert read.json()["source_group"] == card_id
    assert hidden_branch not in rtext
    assert "BOB-HIDDEN-BRANCH-MARKER" not in rtext
    assert "user:bob" not in rtext
    assert "blocked_promotions" not in rtext and "blocked_variants" not in rtext

    # Another player gets the same generic 404 as for a missing suppression.
    other = env.get(f"/news/economy/suppressions/{suppression_id}", actor="user:bob")
    missing = env.get("/news/economy/suppressions/nes_missing_for_audit", actor="user:bob")
    assert other.status_code == 404, other.text
    assert missing.status_code == 404, missing.text
    assert other.json() == missing.json()
    assert "user:alice" not in other.text


def test_unreadable_and_missing_variants_share_the_same_quote_error(flow_env):
    env = flow_env
    alice_private = _root_for(env, "user:alice", "ALICE-UNREADABLE-ROOT")[1]

    by_bob_private = env.post(
        "/news/economy/promotions/quote",
        {"variant_id": alice_private, "recipient_ids": ["user:carol"]},
        actor="user:bob",
    )
    by_bob_missing = env.post(
        "/news/economy/promotions/quote",
        {"variant_id": "variant:missing-for-audit", "recipient_ids": ["user:carol"]},
        actor="user:bob",
    )
    assert by_bob_private.status_code == 404, by_bob_private.text
    assert by_bob_missing.status_code == 404, by_bob_missing.text
    assert by_bob_private.json() == by_bob_missing.json()

    # Suppression quote: unreadable version, missing version and a source group
    # that Bob cannot read all yield the same generic 404, with no quote rows
    # and no cash movement.
    before_quotes = env.count_rows("SELECT COUNT(*) FROM news_economy_quotes")
    before_cash = env.cash("user:bob")
    for payload in (
        {"scope": "VERSION", "target_variant_id": alice_private, "budget_cash": 5.0},
        {"scope": "VERSION", "target_variant_id": "variant:missing-for-audit", "budget_cash": 5.0},
        {"scope": "SOURCE", "source_group": "card:missing-for-audit", "budget_cash": 5.0},
    ):
        resp = env.post("/news/economy/suppressions/quote", payload, actor="user:bob")
        assert resp.status_code == 404, resp.text
    assert env.count_rows("SELECT COUNT(*) FROM news_economy_quotes") == before_quotes
    assert env.cash("user:bob") == pytest.approx(before_cash)

    # Bob cannot accept a quote issued to Alice, and Alice's quote cannot be
    # replayed by Bob even with the same quote_id.
    alice_quote = env.post(
        "/news/economy/suppressions/quote",
        {"scope": "VERSION", "target_variant_id": alice_private, "budget_cash": 5.0},
        actor="user:alice",
    )
    assert alice_quote.status_code == 200, alice_quote.text
    bob_accept = env.post(
        "/news/economy/suppressions",
        {
            "scope": "VERSION",
            "target_variant_id": alice_private,
            "budget_cash": 5.0,
            "quote_id": alice_quote.json()["quote_id"],
            "request_id": f"steal-quote-{uuid4()}",
        },
        actor="user:bob",
    )
    assert bob_accept.status_code == 404, bob_accept.text
    assert env.count_rows("SELECT COUNT(*) FROM news_economy_suppressions") == 0
    assert env.cash("user:bob") == pytest.approx(before_cash)


def test_legacy_operator_suppress_is_admin_only_and_not_a_player_economy_backdoor(flow_env):
    env = flow_env
    alice_root = _root_for(env, "user:alice", "ALICE-OPERATOR-ROOT")[1]
    before_cash = env.cash("user:alice")
    before_suppressions = env.count_rows("SELECT COUNT(*) FROM news_economy_suppressions")
    before_suppressed_events = env.count_rows(
        "SELECT COUNT(*) FROM events WHERE event_type IN "
        "('news.propagation.suppressed','EventType.NEWS_PROPAGATION_SUPPRESSED')"
    )

    body = {
        "actor_id": "user:alice",
        "chain_id": "chain:missing-for-audit",
        "spend_influence": 1,
        "correlation_id": str(uuid4()),
    }
    # Anonymous: strict auth requires a token.
    anon_valid = env.post(
        "/news/suppress",
        {"actor_id": "system", "chain_id": "chain:missing-for-audit", "spend_influence": 0},
    )
    assert anon_valid.status_code == 401, anon_valid.text

    # A player token (even for the root owner) is refused by the handler.
    player = env.post("/news/suppress", body, actor="user:alice")
    assert player.status_code == 403, player.text

    # A wrong admin token is not an operator override.
    bad_admin = env.post(
        "/news/suppress",
        {"actor_id": "system", "chain_id": "chain:missing-for-audit", "spend_influence": 1},
        headers={**env.base_headers, "X-Admin-Token": "wrong-admin-token"},
    )
    assert bad_admin.status_code in (401, 403), bad_admin.text

    # No player side effects were created by the denied attempts.
    assert env.count_rows("SELECT COUNT(*) FROM news_economy_suppressions") == before_suppressions
    assert env.cash("user:alice") == pytest.approx(before_cash)
    assert env.count_rows(
        "SELECT COUNT(*) FROM events WHERE event_type IN "
        "('news.propagation.suppressed','EventType.NEWS_PROPAGATION_SUPPRESSED')"
    ) == before_suppressed_events

    # The legitimate admin operator path is distinguishable from an auth
    # refusal: the request passes the operator guard and then fails validation
    # for the missing chain (not 401/403).
    admin_resp = env.post(
        "/news/suppress",
        {"actor_id": "system", "chain_id": "chain:missing-for-audit", "spend_influence": 0},
        headers=env.admin(),
    )
    assert admin_resp.status_code not in (401, 403), admin_resp.text
    assert admin_resp.status_code in (400, 409, 422), admin_resp.text

    # The legacy supplied variant/actor is not promoted into a new economy row.
    assert env.count_rows("SELECT COUNT(*) FROM news_economy_promotions") == 0
    assert alice_root
    del alice_root


# ---------------------------------------------------------------------------
# M2-A: manual forward / own-receipt flow routes (real token + HTTP)
# ---------------------------------------------------------------------------

_FWD_ROOT_TEXT = "BOB-PRIVATE-ROOT-TEXT"
_FWD_CHILD_TEXT = "ALICE-ONLY-CHILD-TEXT"
_FWD_HIDDEN = "FWD_HIDDEN_ROOT_TRUTH_5e1c"


def _forward_world(env: SimpleNamespace) -> dict:
    """Bob owns root+child; only the child is delivered (to Alice)."""
    svc = env.service()
    card_id, root = create_root_news(
        svc, owner="user:bob", text=_FWD_ROOT_TEXT, deliver_to=()
    )
    child, _ = svc.emit_variant(
        card_id=card_id,
        parent_variant_id=root,
        author_id="user:bob",
        text=_FWD_CHILD_TEXT,
    )
    env.deliver(svc, child, "user:alice", sender="user:bob", reason="SYSTEM_GRANT")
    # Alice also follows Bob, so a followers-mode forward has a real target.
    news_db.follow("user:alice", "user:bob")
    return {"card_id": card_id, "root": root, "child": child}


def test_forward_derives_actor_from_token_and_never_leaks_unreceived_root(flow_env):
    env = flow_env
    world = _forward_world(env)
    root, child, card_id = world["root"], world["child"], world["card_id"]
    fwd_body = {
        "variant_id": child,
        "to_player_ids": ["user:carol"],
        "request_id": f"fwd-{uuid4()}",
    }

    # 1) Anonymous / forged / cross-room tokens cannot forward or read flow.
    anon = env.post("/news/forward", fwd_body)
    assert anon.status_code == 401, anon.text
    forged = env.post(
        "/news/forward", fwd_body, headers={"X-Room-Id": env.room, "X-Player-Token": "bad"}
    )
    assert forged.status_code == 401, forged.text
    other_room, other_token = env.cross_room("user:alice")
    cross = env.post(
        "/news/forward",
        fwd_body,
        headers={"X-Room-Id": env.room, "X-Player-Token": other_token},
    )
    assert cross.status_code == 401, cross.text
    for path in ("/news/flow/received", "/news/flow/compare?card_id=" + card_id):
        anon_read = env.get(path)
        assert anon_read.status_code == 401, anon_read.text
        cross_read = env.get(
            path,
            headers={"X-Room-Id": env.room, "X-Player-Token": other_token},
        )
        assert cross_read.status_code == 401, cross_read.text
    assert env.count_rows("SELECT COUNT(*) FROM news_forward_edges") == 0

    # 2) The body cannot select another actor; admin is not a player.
    spoof = env.post(
        "/news/forward",
        {**fwd_body, "actor_id": "user:bob"},
        actor="user:alice",
    )
    assert spoof.status_code == 403, spoof.text
    admin_only = env.post(
        "/news/forward",
        fwd_body,
        headers={**env.base_headers, "X-Admin-Token": ADMIN_TOKEN},
    )
    assert admin_only.status_code == 401, admin_only.text
    assert env.count_rows("SELECT COUNT(*) FROM news_forward_edges") == 0

    # 3) A real forward emits only sender-known fields and the forwarding/eta
    #    envelope; the unreceived root id, root text and root timing are absent.
    forward = env.post("/news/forward", fwd_body, actor="user:alice")
    assert forward.status_code == 200, forward.text
    body = forward.json()
    body_text = json.dumps(body, ensure_ascii=False, sort_keys=True)
    assert body["actor_id"] == "user:alice"
    assert body["variant_id"] == child
    assert [t["to_user"] for t in body["targets"]] == ["user:carol"]
    assert body["count"] == 1
    assert body["targets"][0]["status"] == "PENDING"
    assert body["targets"][0]["planned_delivered_at"] > body["targets"][0]["sent_at"]
    for forbidden in (
        root,
        _FWD_ROOT_TEXT,
        _FWD_HIDDEN,
        "root_variant_id",
        "root_published_at",
        "natural_window_end",
        "visible_root_variant_id",
    ):
        assert forbidden not in body_text, f"{forbidden!r} leaked in forward response"
    assert "user:bob" not in body_text
    # No immediate delivery at the send instant (positive transfer delay).
    assert env.count_rows(
        "SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ? AND to_player_id = 'user:carol'",
        (child,),
    ) == 0
    assert env.count_rows("SELECT COUNT(*) FROM news_forward_edges") == 1

    # Replay with the same key/targets is idempotent; changing targets under
    # the same key is a conflict and creates nothing new.
    replay = env.post("/news/forward", fwd_body, actor="user:alice")
    assert replay.status_code == 200, replay.text
    # The idempotency layer replays the stored first response; the replay is
    # signalled by the header and by no new edge/delivery being created.
    assert replay.headers.get("Idempotent-Replayed") == "true"
    assert [t["to_user"] for t in replay.json()["targets"]] == ["user:carol"]
    assert env.count_rows("SELECT COUNT(*) FROM news_forward_edges") == 1
    conflict_body = {
        **fwd_body,
        "to_player_ids": ["user:dave"],
        "request_id": fwd_body["request_id"],
    }
    conflict = env.post("/news/forward", conflict_body, actor="user:alice")
    assert conflict.status_code == 409, conflict.text
    assert env.count_rows("SELECT COUNT(*) FROM news_forward_edges") == 1

    # 4) Alice's own receipt projections show only the received child, with no
    #    unreceived root, root timing or hidden truth; other actors cannot read
    #    Alice's receipts via query identity spoofing.
    received = env.get("/news/flow/received", actor="user:alice")
    assert received.status_code == 200, received.text
    rtext = json.dumps(received.json(), ensure_ascii=False, sort_keys=True)
    assert received.json()["actor_id"] == "user:alice"
    assert child in rtext and _FWD_CHILD_TEXT in rtext
    for forbidden in (root, _FWD_ROOT_TEXT, _FWD_HIDDEN, "secret_truth"):
        assert forbidden not in rtext
    compared = env.get(
        "/news/flow/compare", actor="user:alice", params={"variant_id": child}
    )
    assert compared.status_code == 200, compared.text
    cbody = compared.json()
    ctext = json.dumps(cbody, ensure_ascii=False, sort_keys=True)
    assert cbody["actor_id"] == "user:alice"
    assert [v["variant_id"] for v in cbody["variants"]] == [child]
    assert cbody["variants"][0]["visible_root_variant_id"] is None
    assert cbody["variants"][0]["visible_parent_variant_id"] is None
    assert cbody["variants"][0]["visible_ancestors"] == []
    for forbidden in (root, _FWD_ROOT_TEXT, _FWD_HIDDEN, "secret_truth"):
        assert forbidden not in ctext

    # Unreceived and missing anchors share the same generic 404 (no hidden
    # lineage/existence oracle).
    unreceived = env.get(
        "/news/flow/compare", actor="user:alice", params={"variant_id": root}
    )
    missing = env.get(
        "/news/flow/compare",
        actor="user:alice",
        params={"variant_id": "variant:missing-for-audit"},
    )
    assert unreceived.status_code == 404, unreceived.text
    assert missing.status_code == 404, missing.text
    assert unreceived.json() == missing.json()

    # Bob authored the child/root but never received the child: own-receipt
    # flow must still not show it, and his read is not Alice's.
    bob_received = env.get("/news/flow/received", actor="user:bob")
    assert bob_received.status_code == 200, bob_received.text
    assert child not in json.dumps(bob_received.json(), ensure_ascii=False)
    bob_compare = env.get(
        "/news/flow/compare", actor="user:bob", params={"variant_id": child}
    )
    assert bob_compare.status_code == 404, bob_compare.text

    # Query identity spoofing on the read routes is refused by authz.
    for path in (
        "/news/flow/received?player_id=user:bob",
        "/news/flow/received?actor_id=user:bob",
        f"/news/flow/compare?card_id={card_id}&player_id=user:bob",
        f"/news/flow/compare?card_id={card_id}&actor_id=user:bob",
    ):
        spoof_read = env.get(path, actor="user:alice")
        assert spoof_read.status_code == 403, (path, spoof_read.text)
    assert env.count_rows("SELECT COUNT(*) FROM news_forward_edges") == 1


def test_forward_root_fields_are_visible_only_when_sender_received_root(flow_env):
    env = flow_env
    svc = env.service()
    card_id, root = create_root_news(
        svc, owner="user:alice", text="ALICE-ROOT-TEXT", deliver_to=()
    )
    child, _ = svc.emit_variant(
        card_id=card_id,
        parent_variant_id=root,
        author_id="user:alice",
        text="ALICE-CHILD-TEXT",
    )

    # Alice has only the child → forwarding the child must not disclose root.
    body_child = {
        "variant_id": child,
        "to_player_ids": ["user:bob"],
        "request_id": f"fwd-child-{uuid4()}",
    }
    fwd_child = env.post("/news/forward", body_child, actor="user:alice")
    assert fwd_child.status_code == 200, fwd_child.text
    child_text = json.dumps(fwd_child.json(), ensure_ascii=False)
    assert root not in child_text
    assert "root_variant_id" not in child_text
    assert "ALICE-ROOT-TEXT" not in child_text

    # Once Alice actually receives the root, forwarding the root is allowed to
    # report the visible source root and its window.
    # (The root was emitted but not broadcast; deliver a real receipt copy.)
    env.deliver(svc, root, "user:alice", sender="system", reason="SYSTEM_GRANT")
    body_root = {
        "variant_id": root,
        "to_player_ids": ["user:bob"],
        "request_id": f"fwd-root-{uuid4()}",
    }
    fwd_root = env.post("/news/forward", body_root, actor="user:alice")
    assert fwd_root.status_code == 200, fwd_root.text
    root_body = fwd_root.json()
    assert root_body["root_variant_id"] == root
    assert root_body["visible_root_variant_id"] == root
    assert root_body["root_published_at"]
    assert root_body["natural_window_end"]


def test_forward_unreadable_variant_and_bad_targets_fail_without_edges(flow_env):
    env = flow_env
    world = _forward_world(env)
    root, child = world["root"], world["child"]
    # Bob cannot read Alice's private root (Bob owned only his own card).
    before_edges = env.count_rows("SELECT COUNT(*) FROM news_forward_edges")
    unreadable = env.post(
        "/news/forward",
        {"variant_id": child, "to_player_ids": ["user:carol"], "request_id": f"u-{uuid4()}"},
        actor="user:carol",
    )
    missing = env.post(
        "/news/forward",
        {
            "variant_id": "variant:missing-for-audit",
            "to_player_ids": ["user:carol"],
            "request_id": f"m-{uuid4()}",
        },
        actor="user:carol",
    )
    assert unreadable.status_code == 404, unreadable.text
    assert missing.status_code == 404, missing.text
    assert unreadable.json() == missing.json()
    assert env.count_rows("SELECT COUNT(*) FROM news_forward_edges") == before_edges

    # Unknown / self targets are rejected with no edge or delivery; the real
    # sender still never learns an unreceived root through error text.
    unknown = env.post(
        "/news/forward",
        {"variant_id": child, "to_player_ids": ["user:nobody-for-audit"], "request_id": f"x-{uuid4()}"},
        actor="user:alice",
    )
    assert unknown.status_code == 400, unknown.text
    self_target = env.post(
        "/news/forward",
        {"variant_id": child, "to_player_ids": ["user:alice"], "request_id": f"s-{uuid4()}"},
        actor="user:alice",
    )
    assert self_target.status_code == 400, self_target.text
    for resp in (unknown, self_target):
        text = resp.text
        assert root not in text
        assert _FWD_ROOT_TEXT not in text
        assert _FWD_HIDDEN not in text
    assert env.count_rows("SELECT COUNT(*) FROM news_forward_edges") == before_edges
    assert root


# ---------------------------------------------------------------------------
# M2-B: observer history / replay / review routes (real token + HTTP)
# ---------------------------------------------------------------------------

_HIST_ROUTES = (
    "/history/current",
    "/history/changes",
    "/history/state",
    "/history/items?view=time",
    f"/history/at?as_of={NOW.isoformat()}",
    "/history/experiences",
    "/history/chronicle",
    "/history/review",
    "/history/offline",
)


def _private_world_with_child_only_for_alice(env):
    """Bob creates root+child; only Alice receives the child (not the root)."""
    svc = env.service()
    card_id, root = create_root_news(
        svc, owner="user:bob", text=_FWD_ROOT_TEXT, deliver_to=()
    )
    child, _ = svc.emit_variant(
        card_id=card_id,
        parent_variant_id=root,
        author_id="user:bob",
        text=_FWD_CHILD_TEXT,
    )
    env.deliver(svc, child, "user:alice", sender="user:bob", reason="SYSTEM_GRANT")
    return {"card_id": card_id, "root": root, "child": child}


def test_history_routes_require_token_and_reject_foreign_observer_or_time_overrides(flow_env):
    env = flow_env
    world = _private_world_with_child_only_for_alice(env)
    root, child = world["root"], world["child"]

    # 1) Anonymous / forged / cross-room tokens cannot read any history route.
    other_room, other_token = env.cross_room("user:alice")
    for path in _HIST_ROUTES:
        anon = env.get(path)
        assert anon.status_code == 401, (path, anon.text)
        forged = env.get(
            path, headers={"X-Room-Id": env.room, "X-Player-Token": "forged"}
        )
        assert forged.status_code == 401, (path, forged.text)
        cross = env.get(
            path, headers={"X-Room-Id": env.room, "X-Player-Token": other_token}
        )
        assert cross.status_code == 401, (path, cross.text)
        admin_only = env.get(
            path, headers={**env.base_headers, "X-Admin-Token": ADMIN_TOKEN}
        )
        assert admin_only.status_code == 401, (path, admin_only.text)

    # 2) Query parameters can never select another observer/account.
    foreign_keys = (
        "observer",
        "observer_id",
        "player_id",
        "account_id",
        "viewer",
        "for_user",
    )
    for path in (
        "/history/current",
        "/history/items?view=time",
        f"/history/at?as_of={NOW.isoformat()}",
    ):
        for key in foreign_keys:
            sep = "&" if "?" in path else "?"
            resp = env.get(f"{path}{sep}{key}=user:bob", actor="user:alice")
            assert resp.status_code in (400, 403), (path, key, resp.text)
            assert "user:bob" not in resp.text

    # 3) Transition-time and clock-override query parameters are rejected except
    #    the documented ``as_of`` replay cutoff on /history/at.
    for bad in (
        "/history/current?now=2027-01-01T00:00:00%2B00:00",
        "/history/current?as_of=2027-01-01T00:00:00%2B00:00",
        "/history/items?view=time&tick_at=2027-01-01T00:00:00%2B00:00",
        "/history/at?as_of=2099-01-01T00:00:00%2B00:00&now=2099-01-01T00:00:00%2B00:00",
    ):
        resp = env.get(bad, actor="user:alice")
        assert resp.status_code == 400, (bad, resp.text)
    no_as_of = env.get("/history/at", actor="user:alice")
    assert no_as_of.status_code == 400, no_as_of.text
    # Invalid query values are generic 400s, never tracebacks or private data.
    for bad in (
        "/history/items?view=bogus",
        "/history/items?view=company",
        "/history/items?view=time&limit=0",
        "/history/current?limit=abc",
    ):
        resp = env.get(bad, actor="user:alice")
        assert resp.status_code == 400, (bad, resp.text)
        assert root not in resp.text and child not in resp.text
        assert _FWD_ROOT_TEXT not in resp.text and _FWD_CHILD_TEXT not in resp.text

    # 4) Future as_of is clamped to the room clock, never treated as access to
    #    later material; the observer response echoes only the token actor.
    future = env.get(
        "/history/at",
        actor="user:alice",
        params={"as_of": (NOW + timedelta(hours=1)).isoformat()},
    )
    assert future.status_code == 200, future.text
    fbody = future.json()
    assert fbody["observer"] == "user:alice"
    assert fbody["clamped_to_now"] is True
    assert fbody["as_of"] == fbody["room_now"]
    # Alice knows only the child at NOW, not the root.
    ftext = json.dumps(fbody, ensure_ascii=False, sort_keys=True)
    assert _FWD_CHILD_TEXT in ftext
    for forbidden in (root, _FWD_ROOT_TEXT, _FWD_HIDDEN, "secret_truth"):
        assert forbidden not in ftext

    # 5) A real legacy/observer route cannot be reached by spoofing the actor
    #    through a query parameter on an allowed history read.
    allowed = env.get("/history/current", actor="user:alice")
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["observer"] == "user:alice"
    # The response may legitimately carry the sender/author of Alice's own
    # receipt (user:bob); what must not change is the selected observer.
    assert '"observer":"user:bob"' not in allowed.text


def test_history_observer_views_never_leak_unreceived_root_or_other_actors(flow_env):
    env = flow_env
    world = _private_world_with_child_only_for_alice(env)
    root, child, card_id = world["root"], world["child"], world["card_id"]
    forbidden_common = (root, _FWD_ROOT_TEXT, _FWD_HIDDEN, "secret_truth", "HIDDEN-TRUTH-MARKER")

    # Alice's own views may contain the child she received, but never the
    # unreceived root, its text, root id or hidden truth.
    alice_routes = (
        ("items", "/history/items?view=time"),
        ("at", f"/history/at?as_of={NOW.isoformat()}"),
        ("current", "/history/current"),
        ("changes", "/history/changes"),
        ("state", "/history/state"),
        ("experiences", "/history/experiences"),
        ("offline", "/history/offline"),
        ("review", "/history/review"),
        ("chronicle", "/history/chronicle"),
    )
    for label, path in alice_routes:
        if label == "at":
            resp = env.get("/history/at", actor="user:alice", params={"as_of": NOW.isoformat()})
        else:
            resp = env.get(path, actor="user:alice")
        assert resp.status_code == 200, (label, resp.text)
        assert resp.json().get("observer") == "user:alice", (label, resp.text)
        text = resp.text
        for forbidden in forbidden_common:
            assert forbidden not in text, (label, forbidden, resp.text[:2000])

    # Bob authored the root and child but never received either; none of his
    # observer views may show them (authorship is not a receipt).
    for label, path in alice_routes:
        if label == "at":
            resp = env.get("/history/at", actor="user:bob", params={"as_of": NOW.isoformat()})
        else:
            resp = env.get(path, actor="user:bob")
        assert resp.status_code == 200, (label, resp.text)
        text = resp.text
        assert child not in text, (label, "child", resp.text[:2000])
        assert _FWD_CHILD_TEXT not in text, (label, resp.text[:2000])
        for forbidden in forbidden_common:
            assert forbidden not in text, (label, forbidden, resp.text[:2000])
        assert "user:alice" not in text, (label, resp.text[:2000])

    # A page cursor minted for Alice cannot expose Alice's items in Bob's
    # read, nor change Bob's filtered result set/counts.
    alice_page = env.get("/history/items?view=time&limit=1", actor="user:alice")
    assert alice_page.status_code == 200, alice_page.text
    assert alice_page.json()["returned"] == 1
    cursor = alice_page.json()["next_cursor"]
    if cursor:
        bob_page = env.get(
            "/history/items", actor="user:bob", params={"view": "time", "limit": 1, "cursor": cursor}
        )
        # Cursor scopes should reject foreign/other-observer cursors or at
        # minimum return no Alice item; either is safe.
        assert bob_page.status_code in (200, 400), bob_page.text
        if bob_page.status_code == 200:
            assert child not in bob_page.text and "user:alice" not in bob_page.text
            assert bob_page.json()["items"] == []
            assert bob_page.json()["returned"] == 0
        assert root not in bob_page.text


def test_history_as_of_separates_known_then_from_later_learned(flow_env):
    env = flow_env
    svc = env.service()
    card_id, root = create_root_news(
        svc, owner="user:bob", text=_FWD_ROOT_TEXT, deliver_to=()
    )
    child, _ = svc.emit_variant(
        card_id=card_id,
        parent_variant_id=root,
        author_id="user:bob",
        text=_FWD_CHILD_TEXT,
    )
    # t0: Alice receives only the child.
    env.set_now(NOW)
    env.deliver(svc, child, "user:alice", sender="user:bob", reason="SYSTEM_GRANT")
    # t+100: Alice later receives the root as well.
    env.set_now(NOW + timedelta(seconds=100))
    env.deliver(svc, root, "user:alice", sender="user:bob", reason="SYSTEM_GRANT")
    cutoff = NOW + timedelta(seconds=50)

    # Replay at t+50 must contain only the child, and must not backfill the
    # later-received root or its lineage into the earlier observer snapshot.
    early = env.get(
        "/history/at",
        actor="user:alice",
        params={"as_of": cutoff.isoformat()},
    )
    assert early.status_code == 200, early.text
    ebody = early.json()
    assert "later_learned" not in ebody
    eitems = ebody["items"]
    assert eitems, early.text
    assert all(item.get("kind") != "news" or item.get("variant_id") == child for item in eitems), ebody
    ettext = json.dumps(eitems, ensure_ascii=False, sort_keys=True)
    assert root not in ettext, ettext
    assert _FWD_ROOT_TEXT not in ettext
    assert _FWD_HIDDEN not in ettext
    assert "HIDDEN-TRUTH-MARKER" not in ettext

    # include_later keeps later items in a separate section, never mixed into
    # the "known at as_of" items.
    early_later = env.get(
        "/history/at",
        actor="user:alice",
        params={"as_of": cutoff.isoformat(), "include_later": "true"},
    )
    assert early_later.status_code == 200, early_later.text
    lbody = early_later.json()
    litems = lbody["items"]
    assert all(item.get("kind") != "news" or item.get("variant_id") == child for item in litems)
    later_items = lbody.get("later_learned") or []
    later_ids = [item.get("variant_id") for item in later_items if item.get("kind") == "news"]
    assert root in later_ids, lbody
    later_text = json.dumps(later_items, ensure_ascii=False, sort_keys=True)
    assert _FWD_ROOT_TEXT in later_text
    # The child's known-at item must not have gained the later root lineage.
    child_item = next(
        item for item in litems if item.get("kind") == "news" and item.get("variant_id") == child
    )
    child_text = json.dumps(child_item, ensure_ascii=False, sort_keys=True)
    assert root not in child_text, child_item

    # At t+100 both receipts are known.
    later = env.get(
        "/history/at",
        actor="user:alice",
        params={"as_of": (NOW + timedelta(seconds=100)).isoformat()},
    )
    assert later.status_code == 200, later.text
    known_ids = {
        item.get("variant_id") for item in later.json()["items"] if item.get("kind") == "news"
    }
    assert {child, root}.issubset(known_ids), later.json()

    # Bob never received either version; his replay at the same cutoffs stays
    # empty even with include_later, and never shows Alice's receipts.
    for cutoff_dt, include in ((cutoff, "false"), (cutoff, "true"), (NOW + timedelta(seconds=100), "true")):
        bob = env.get(
            "/history/at",
            actor="user:bob",
            params={"as_of": cutoff_dt.isoformat(), "include_later": include},
        )
        assert bob.status_code == 200, bob.text
        assert child not in bob.text and root not in bob.text
        assert _FWD_CHILD_TEXT not in bob.text and _FWD_ROOT_TEXT not in bob.text
        assert "user:alice" not in bob.text
