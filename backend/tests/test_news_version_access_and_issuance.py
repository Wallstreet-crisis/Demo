"""P0 news-version access and formal-issuance semantics.

Covers design 21/22 version-level rights:
* main-card ownership / publisher status opens only the root version;
* a private derivative stays private to its author/recipients;
* formal issuance credentials belong to one exact version, never to the card
  wrapper, a copied card, a retelling or a player rewrite;
* a copied card with the same words/kind/tags is still an ordinary report;
* ownership transfer keeps the old holder's received copy but does not move
  the old holder's private derivatives to the new owner;
* broadcast and private forwarding obey read vs public-disclosure rights.
"""
from __future__ import annotations

import sys
import asyncio
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from attestation_fixture import T0, T1, T2, env  # noqa: E402

from ifrontier.infra.sqlite import news_issuance as issuance_db  # noqa: E402
from ifrontier.infra.sqlite import news as news_db  # noqa: E402
from ifrontier.infra.sqlite.event_store import SqliteEventStore  # noqa: E402
from ifrontier.services.news import NewsService  # noqa: E402
from ifrontier.services.news_evidence import NewsEvidenceService  # noqa: E402
from ifrontier.services.news_evidence_primitives import EvidenceError  # noqa: E402
from ifrontier.services.news_evidence_sources import resolve_news_variant  # noqa: E402
from ifrontier.services.news_mutation import NewsMutationService  # noqa: E402
from ifrontier.services.contract_agent import ContractAgent  # noqa: E402
from ifrontier.services.contracts import ContractService  # noqa: E402
from ifrontier.services.chat import ChatService  # noqa: E402
from ifrontier.services.user_capabilities import UserCapabilityFacade  # noqa: E402
from ifrontier.services import market_reaction_trace as trace_service  # noqa: E402


@pytest.fixture(autouse=True)
def _linear_cheap_pricing(monkeypatch):
    """Keep mutation charges observable but affordable for permission tests."""
    monkeypatch.setenv("IF_NEWS_MUTATION_FIRST_CHAR_CASH", "0.01")
    monkeypatch.setenv("IF_NEWS_MUTATION_GROWTH_RATIO", "1.0")


def _news() -> NewsService:
    return NewsService(SqliteEventStore())


def _mk(news: NewsService, *, actor: str, text: str, kind: str = "LEAK", tags=None, at: str = T0, symbols=None):
    card_id, _ = news.create_card(
        kind=kind,
        image_anchor_id=None,
        image_uri=None,
        truth_payload={"note": "test"},
        symbols=list(symbols or ["AAA"]),
        tags=list(tags or ["test"]),
        actor_id=actor,
        now=at,
    )
    variant_id, _ = news.emit_variant(card_id=card_id, author_id=actor, text=text, now=at)
    return card_id, variant_id


def _deliver(news: NewsService, variant_id: str, to_player: str, *, at: str = T1, reason: str = "PRIVATE_BRIEF", frm: str = "system"):
    return news.deliver_variant(
        variant_id=variant_id,
        to_player_id=to_player,
        from_actor_id=frm,
        visibility_level="NORMAL",
        delivery_reason=reason,
        now=at,
    )


def _owns(card_id: str, user_id: str) -> bool:
    return any(
        str(row.get("card_id") or "") == card_id
        for row in news_db.list_owned_cards(user_id=user_id, limit=50)
    )


def test_owner_and_publisher_open_only_the_root_version(env):
    env.new_room()
    env.set_time(T0)
    news = _news()

    # (a) Owner: card published by system, ownership granted to Alice.
    owner_card, owner_root = _mk(news, actor="system", text="root for owner")
    news.grant_ownership(card_id=owner_card, to_user_id="user:alice", granter_id="system", now=T0)
    assert _owns(owner_card, "user:alice")
    _deliver(news, owner_root, "user:bob")
    bob_child = NewsMutationService(news).commit_mutation(
        parent_variant_id=owner_root, editor_id="user:bob", new_text="bob private owner-card note", now=T1
    ).new_variant_id
    assert resolve_news_variant("user:alice", variant_id=owner_root)["snapshot"]["text"] == "root for owner"
    with pytest.raises(EvidenceError) as exc:
        resolve_news_variant("user:alice", variant_id=bob_child)
    assert exc.value.status == "UNAUTHORIZED"
    versions = {h["version_id"] for h in NewsEvidenceService().search_holdings("user:alice")["holdings"]}
    assert owner_root in versions and bob_child not in versions

    # (b) Publisher: Alice publishes the card but does not own it. Bob receives
    # the root and writes a private derivative; Alice still cannot read it.
    pub_card, pub_root = _mk(news, actor="user:alice", text="root for publisher")
    _deliver(news, pub_root, "user:bob")
    bob_child2 = NewsMutationService(news).commit_mutation(
        parent_variant_id=pub_root, editor_id="user:bob", new_text="bob private publisher-card note", now=T1
    ).new_variant_id
    assert resolve_news_variant("user:alice", variant_id=pub_root)["snapshot"]["text"] == "root for publisher"
    with pytest.raises(EvidenceError) as exc2:
        resolve_news_variant("user:alice", variant_id=bob_child2)
    assert exc2.value.status == "UNAUTHORIZED"

    # Bob authored both derivatives, so he can read them.
    assert resolve_news_variant("user:bob", variant_id=bob_child)["snapshot"]["text"] == "bob private owner-card note"
    assert resolve_news_variant("user:bob", variant_id=bob_child2)["snapshot"]["text"] == "bob private publisher-card note"


def test_private_derivative_read_and_broadcast_rights(env):
    env.new_room()
    env.set_time(T0)
    news = _news()
    card_id, root = _mk(news, actor="user:alice", text="original")
    news.grant_ownership(card_id=card_id, to_user_id="user:alice", granter_id="user:alice", now=T0)
    _deliver(news, root, "user:bob", frm="user:alice")
    child = NewsMutationService(news).commit_mutation(
        parent_variant_id=root, editor_id="user:bob", new_text="private rewrite", now=T1
    ).new_variant_id

    # Author (Bob) may read the child; Carol has no relation; Alice owns only root.
    assert resolve_news_variant("user:bob", variant_id=child)["snapshot"]["text"] == "private rewrite"
    for denied in ("user:carol", "user:alice"):
        with pytest.raises(EvidenceError) as exc:
            resolve_news_variant(denied, variant_id=child)
        assert exc.value.status == "UNAUTHORIZED"
    with pytest.raises(EvidenceError):
        resolve_news_variant("public", variant_id=child)

    # Deliver the child to Carol: the recipient may read/hold it, but not resell.
    _deliver(news, child, "user:carol", reason="PRIVATE_BRIEF", frm="user:bob")
    carol = resolve_news_variant("user:carol", variant_id=child)
    assert carol["snapshot"]["text"] == "private rewrite"
    assert carol["permissions"]["hold"] is True and carol["permissions"]["resale"] is False

    # Bob is the author of the child, so he may publish it; Carol (recipient
    # only) may not turn Bob's private version into a public broadcast.
    with pytest.raises(ValueError):
        news.broadcast_variant(
            variant_id=child, channel="GLOBAL", visibility_level="NORMAL", actor_id="user:carol", now=T2
        )
    with pytest.raises(EvidenceError):
        resolve_news_variant("public", variant_id=child)
    news.broadcast_variant(
        variant_id=child, channel="GLOBAL", visibility_level="NORMAL", actor_id="user:bob", now=T2
    )
    pub = resolve_news_variant("user:mallory", variant_id=child)
    assert pub["snapshot"]["source_class"] == "PUBLIC_REPORT"
    assert pub["snapshot"]["issuance"] is None


def test_formal_issuance_is_version_specific_and_not_inherited(env):
    env.new_room()
    env.set_time(T0)
    news = _news()
    card_id, official_root = _mk(
        news,
        actor="system",
        text="Official notice: dividend paid.",
        kind="DISCLOSURE",
        tags=["company_disclosure"],
        at=T0,
    )
    issuance = issuance_db.get_issuance(official_root)
    assert issuance is not None and issuance["source_type"] == "system_disclosure"
    news.broadcast_variant(
        variant_id=official_root, channel="GLOBAL_MANDATORY", visibility_level="NORMAL", actor_id="system", now=T1
    )
    official = resolve_news_variant("user:carol", variant_id=official_root)
    assert official["snapshot"]["source_class"] == "FORMAL_ANNOUNCEMENT"
    assert official["snapshot"]["issuance"]["variant_id"] == official_root
    # Forwarding the same version keeps its true origin and formal credential.
    _deliver(news, official_root, "user:bob", frm="user:carol")
    forwarded = resolve_news_variant("user:bob", variant_id=official_root)
    assert forwarded["snapshot"]["source_class"] == "FORMAL_ANNOUNCEMENT"
    assert forwarded["snapshot"]["issuance"]["variant_id"] == official_root

    # A player rewrite on the same official card: no inherited seal.
    news.grant_ownership(card_id=card_id, to_user_id="user:alice", granter_id="system", now=T0)
    _deliver(news, official_root, "user:alice", frm="system")
    rewrite = NewsMutationService(news).commit_mutation(
        parent_variant_id=official_root,
        editor_id="user:alice",
        new_text="Official notice: dividend cancelled.",
        now=T2,
    ).new_variant_id
    news.broadcast_variant(
        variant_id=rewrite, channel="GLOBAL_MANDATORY", visibility_level="NORMAL", actor_id="user:alice", now=T2
    )
    rewritten = resolve_news_variant("user:mallory", variant_id=rewrite)
    assert rewritten["snapshot"]["source_class"] == "PUBLIC_REPORT"
    assert rewritten["snapshot"]["issuance"] is None
    # The original official version keeps its own identity and text.
    assert resolve_news_variant("user:mallory", variant_id=official_root)["snapshot"]["source_class"] == "FORMAL_ANNOUNCEMENT"

    # A hand-copied card with identical words and spoofed-looking kind/tags is
    # still a new publisher's ordinary report.
    copy_card, copied_root = _mk(
        news,
        actor="user:bob",
        text="Official notice: dividend paid.",
        kind="DISCLOSURE",
        tags=["company_disclosure", "world_fact"],
        at=T2,
    )
    assert issuance_db.get_issuance(copied_root) is None
    news.broadcast_variant(
        variant_id=copied_root, channel="GLOBAL_MANDATORY", visibility_level="NORMAL", actor_id="user:bob", now=T2
    )
    copied = resolve_news_variant("user:mallory", variant_id=copied_root)
    assert copied["snapshot"]["source_class"] == "PUBLIC_REPORT"
    assert copied["snapshot"]["issuance"] is None
    assert copied["source_group"] != official["source_group"]


def test_ownership_transfer_does_not_move_private_history(env):
    env.new_room()
    env.set_time(T0)
    env.fund("user:carol", 100_000.0)
    news = _news()
    card_id, root = _mk(news, actor="system", text="seller's root")
    news.grant_ownership(card_id=card_id, to_user_id="user:alice", granter_id="system", now=T0)
    # Alice authored a private derivative on the card before the sale.
    seller_child = NewsMutationService(news).commit_mutation(
        parent_variant_id=root, editor_id="user:alice", new_text="seller private note", now=T1
    ).new_variant_id
    # Carol authored another private derivative; Alice received a copy.
    _deliver(news, root, "user:carol", frm="system")
    carol_child = NewsMutationService(news).commit_mutation(
        parent_variant_id=root, editor_id="user:carol", new_text="carol private note", now=T1
    ).new_variant_id
    _deliver(news, carol_child, "user:alice", frm="user:carol")

    # Historical pack built by Alice before the sale remains readable to Alice.
    svc = NewsEvidenceService()
    pack = svc.build_pack(
        "user:alice",
        items=[{"variant_id": root}, {"variant_id": seller_child}, {"variant_id": carol_child}],
        purpose="CASE",
        title="alice history",
    )
    assert pack["ok"] is True
    old_pack_id = pack["pack"]["pack_id"]

    # Transfer root ownership to Dave (the old owner loses current ownership).
    news.transfer_ownership(
        card_id=card_id,
        from_user_id="user:alice",
        to_user_id="user:dave",
        transferred_by="user:alice",
        now=T2,
    )
    # Dave gets the root (ownership) but not Alice's or Carol's private derivatives
    # and not Alice's private pack.
    assert resolve_news_variant("user:dave", variant_id=root)["snapshot"]["text"] == "seller's root"
    for hidden in (seller_child, carol_child):
        with pytest.raises(EvidenceError):
            resolve_news_variant("user:dave", variant_id=hidden)
    denied_pack = svc.get_pack(old_pack_id, "user:dave")
    assert denied_pack.get("ok") is not True
    # Alice keeps her authored derivative, her delivered copy of Carol's note,
    # and her historical pack; she no longer has ownership-based access to root.
    assert resolve_news_variant("user:alice", variant_id=seller_child)["snapshot"]["text"] == "seller private note"
    assert resolve_news_variant("user:alice", variant_id=carol_child)["snapshot"]["text"] == "carol private note"
    assert svc.get_pack(old_pack_id, "user:alice").get("ok") is True
    with pytest.raises(EvidenceError):
        resolve_news_variant("user:alice", variant_id=root)


def test_reader_broadcast_and_private_forward_permissions(env):
    env.new_room()
    env.set_time(T0)
    news = _news()
    card_id, root = _mk(news, actor="user:alice", text="private source")
    news.grant_ownership(card_id=card_id, to_user_id="user:alice", granter_id="user:alice", now=T0)
    _deliver(news, root, "user:bob", frm="user:alice")
    # Bob may forward privately to Carol (he can read the root)...
    _deliver(news, root, "user:carol", frm="user:bob")
    assert resolve_news_variant("user:carol", variant_id=root)["snapshot"]["text"] == "private source"
    # ...but Bob (a recipient, not owner/author/publisher) may not globally
    # broadcast Alice's private version.
    with pytest.raises(ValueError):
        news.broadcast_variant(
            variant_id=root, channel="GLOBAL", visibility_level="NORMAL", actor_id="user:bob", now=T1
        )
    with pytest.raises(EvidenceError):
        resolve_news_variant("public", variant_id=root)
    # Alice (owner) may broadcast; the public then reads it.
    news.broadcast_variant(
        variant_id=root, channel="GLOBAL", visibility_level="NORMAL", actor_id="user:alice", now=T1
    )
    assert resolve_news_variant("public", variant_id=root)["snapshot"]["text"] == "private source"


def test_one_card_with_formal_original_secret_rewrite_public_rewrite_and_formal_correction(env):
    env.new_room()
    env.set_time(T0)
    env.fund("user:carol", 100_000.0)
    news = _news()
    card_id, official_root = _mk(
        news,
        actor="system",
        text="Official notice: bridge open.",
        kind="DISCLOSURE",
        tags=["company_disclosure"],
        at=T0,
    )
    news.grant_ownership(card_id=card_id, to_user_id="user:alice", granter_id="system", now=T0)
    news.broadcast_variant(
        variant_id=official_root, channel="GLOBAL_MANDATORY", visibility_level="NORMAL", actor_id="system", now=T1
    )

    # (1) Bob receives the official root and makes a secret derivative.
    _deliver(news, official_root, "user:bob", frm="system", at=T1)
    secret = NewsMutationService(news).commit_mutation(
        parent_variant_id=official_root,
        editor_id="user:bob",
        new_text="Official notice: bridge closed.",
        now=T1,
    ).new_variant_id

    # (2) Carol receives the root, makes her own rewrite and publishes it.
    _deliver(news, official_root, "user:carol", frm="system", at=T1)
    public_rewrite = NewsMutationService(news).commit_mutation(
        parent_variant_id=official_root,
        editor_id="user:carol",
        new_text="Official notice: bridge closed by order.",
        now=T1,
    ).new_variant_id
    news.broadcast_variant(
        variant_id=public_rewrite, channel="GLOBAL_MANDATORY", visibility_level="NORMAL", actor_id="user:carol", now=T2
    )

    # (3) A trusted formal correction references the original version.
    correction, _ = news.emit_variant(
        card_id=card_id,
        author_id="system",
        text="Official correction: bridge open; previous closure notice withdrawn.",
        parent_variant_id=official_root,
        now=T2,
        issuance={
            "issuer_kind": "SYSTEM",
            "source_type": "formal_correction",
            "source_ref": f"correction:{card_id}",
            "issued_at": T2,
            "corrects_variant_id": official_root,
            "supersedes_variant_id": official_root,
            "scope": {"card_kind": "DISCLOSURE"},
        },
    )
    news.broadcast_variant(
        variant_id=correction, channel="GLOBAL_MANDATORY", visibility_level="NORMAL", actor_id="system", now=T2
    )

    # Public classes: only the official root and the trusted correction carry
    # a formal credential; the player rewrites are public reports/private intel.
    root_view = resolve_news_variant("public", variant_id=official_root)
    assert root_view["snapshot"]["source_class"] == "FORMAL_ANNOUNCEMENT"
    assert root_view["snapshot"]["version_relation"] == "original"
    assert root_view["snapshot"]["issuance"]["variant_id"] == official_root
    assert "company_disclosure" in root_view["snapshot"]["tags"]
    rewrite_view = resolve_news_variant("public", variant_id=public_rewrite)
    assert rewrite_view["snapshot"]["source_class"] == "PUBLIC_REPORT"
    assert rewrite_view["snapshot"]["issuance"] is None
    assert rewrite_view["snapshot"]["version_relation"] == "correction"
    assert "company_disclosure" not in rewrite_view["snapshot"]["tags"]
    correction_view = resolve_news_variant("public", variant_id=correction)
    assert correction_view["snapshot"]["source_class"] == "FORMAL_ANNOUNCEMENT"
    assert correction_view["snapshot"]["version_relation"] == "correction"
    assert correction_view["snapshot"]["issuance"]["source_type"] == "formal_correction"
    assert correction_view["snapshot"]["issuance"]["corrects_variant_id"] == official_root

    # The card owner can read the official root and public versions but not
    # Bob's secret derivative; the secret derivative was never public.
    for allowed in (official_root, public_rewrite, correction):
        assert resolve_news_variant("user:alice", variant_id=allowed)["snapshot"]["text"]
    with pytest.raises(EvidenceError) as exc:
        resolve_news_variant("user:alice", variant_id=secret)
    assert exc.value.status == "UNAUTHORIZED"
    with pytest.raises(EvidenceError):
        resolve_news_variant("public", variant_id=secret)
    assert resolve_news_variant("user:bob", variant_id=secret)["snapshot"]["source_class"] == "PRIVATE_INTEL"
    assert resolve_news_variant("user:bob", variant_id=secret)["snapshot"]["issuance"] is None

    # Version-chain view for the owner lists only versions she may read.
    chain = NewsMutationService(news).version_chain(variant_id=public_rewrite, player_id="user:alice")
    visible_ids = {item.get("variant_id") for item in chain.get("versions") or []}
    assert secret not in visible_ids
    assert official_root in visible_ids and public_rewrite in visible_ids

    # Evidence pack can include the official root + public rewrite + formal
    # correction, but adding Bob's secret derivative is refused.
    svc = NewsEvidenceService()
    ok_pack = svc.build_pack(
        "user:alice",
        items=[{"variant_id": official_root}, {"variant_id": public_rewrite}, {"variant_id": correction}],
        purpose="CASE",
        title="boundary pack",
    )
    assert ok_pack["ok"] is True
    refused = svc.build_pack(
        "user:alice",
        items=[{"variant_id": official_root}, {"variant_id": secret}],
        purpose="CASE",
        title="must not include secret",
    )
    assert refused.get("ok") is not True


def test_user_capability_news_helpers_use_authorized_service_paths(env):
    env.new_room()
    env.set_time(T0)
    news = _news()
    facade = UserCapabilityFacade(
        "alice",
        ContractService(SqliteEventStore()),
        ContractAgent(),
        ChatService(event_store=SqliteEventStore()),
        news,
    )
    card_id = facade.create_news_card(
        kind="RUMOR", text="alice commentary", symbols=["AAA"]
    )
    root = news_db.get_variant(
        next(
            str(row["variant_id"])
            for row in news_db.list_variants_by_card(card_id=card_id, limit=10)
        )
    )
    assert root["text"] == "alice commentary" and root["author_id"] == "user:alice"

    # The AI-skill helper can issue on the player's own empty card but cannot
    # inject a variant into another player's card.
    own_empty = facade.create_news_card(kind="RUMOR", text="")
    emitted = facade.emit_news_variant(card_id=own_empty, text="new original text")
    assert emitted["variant_id"] and emitted["source_id"] == own_empty
    other_card, other_variant = _mk(news, actor="user:bob", text="bob private")
    with pytest.raises(Exception):
        facade.emit_news_variant(card_id=other_card, text="alice takeover")

    # Private propagation/broadcast of a version Alice cannot read is refused
    # even when Alice has no followers (no silent 0-delivery success).
    with pytest.raises(ValueError):
        facade.propagate_news(variant_id=other_variant)
    with pytest.raises(ValueError):
        facade.broadcast_news(variant_id=other_variant, channel="GLOBAL")
    # Her own readable version propagates normally (zero followers -> 0 sent).
    assert facade.propagate_news(variant_id=emitted["variant_id"]) == {
        "variant_id": emitted["variant_id"],
        "delivered": 0,
    }


def test_market_reaction_trace_api_is_admin_scoped_and_filterable(env, monkeypatch):
    env.new_room()
    env.set_time(T0)
    trace_id = trace_service.record_trace(
        role="trader",
        account_id="user:alice",
        trigger_type="delivery",
        variant_id="v-test",
        noticed=True,
        outcome="FILLED",
        judgment={"decisions": [{"symbol": "AAA", "action": "SELL"}]},
        now=T0,
    )
    from ifrontier.app import market_reaction_api as api_mod

    listed = asyncio.run(
        api_mod.list_market_reaction_traces(
            account_id="user:alice", variant_id="v-test", limit=10
        )
    )
    assert listed["count"] == 1
    assert listed["traces"][0]["trace_id"] == trace_id
    assert listed["traces"][0]["judgment"]["decisions"][0]["symbol"] == "AAA"
    assert asyncio.run(api_mod.list_market_reaction_traces(account_id="user:bob"))["count"] == 0
    single = asyncio.run(api_mod.get_market_reaction_trace(trace_id))
    assert single["trace_id"] == trace_id

    from ifrontier.app.authz import _authorize_request

    monkeypatch.setenv("IF_ADMIN_TOKEN", "trace-admin-secret")
    assert _authorize_request(
        method="GET",
        path="/studio/market-reactions/traces",
        query={},
        headers={},
        payload=None,
        room="r",
    ) == (403, "studio/debug access requires a valid admin token")
    assert (
        _authorize_request(
            method="GET",
            path="/studio/market-reactions/traces",
            query={},
            headers={"x-admin-token": "trace-admin-secret"},
            payload=None,
            room="r",
        )
        is None
    )
