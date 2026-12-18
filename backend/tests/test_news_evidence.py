"""News evidence materials: references, packs, rights, same-source and contracts.

Covers design 18 E01/E02's private-intelligence evidence layer without a second
inventory.  Every test uses an isolated real SQLite room, the real
``NewsService``/``ContractService``/event store and the existing ownership,
delivery and version semantics.  No network or model is used.

Scope of this file:
* referencing a specific version one lawfully holds/reads (owner, inbox,
  purchaser, author, public broadcast) and generic denial for everyone else;
* same-source retellings/corrections grouped, never counted as independent;
* declarations ("someone said X") are statements only and write no fact;
* independent display / formal-submission / public-disclosure / resale rights,
  explicit scoped disclosure retaining the base draft;
* immutable contract references bound to a terms digest, locked after signing;
* structured secretary search over holdings/packs;
* idempotency, restart/read-only stability, unavailable sources/insufficient.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from attestation_fixture import T0, T1, T2, env  # noqa: E402

from ifrontier.infra.sqlite import news_evidence as evidence_db  # noqa: E402
from ifrontier.infra.sqlite.db import close_connection, get_connection  # noqa: E402
from ifrontier.infra.sqlite.event_store import SqliteEventStore  # noqa: E402
from ifrontier.services.contracts import ContractService  # noqa: E402
from ifrontier.services.news import NewsService  # noqa: E402
from ifrontier.services.news_evidence import NewsEvidenceService  # noqa: E402
from ifrontier.services.news_evidence_sources import contract_terms_digest  # noqa: E402


def _news() -> NewsService:
    return NewsService(SqliteEventStore())


def _mk_card(news: NewsService, *, actor: str, text: str, kind: str = "LEAK", at: str = T0):
    card_id, _event = news.create_card(
        kind=kind,
        image_anchor_id=None,
        image_uri=None,
        truth_payload={"note": "test"},
        symbols=["AAA"],
        tags=["test"],
        actor_id=actor,
        now=at,
    )
    variant_id, _v = news.emit_variant(
        card_id=card_id, author_id=actor, text=text, parent_variant_id=None, now=at
    )
    return card_id, variant_id


def _deliver(news: NewsService, variant_id: str, to_player: str, *, at: str = T0, reason: str = "PRIVATE_BRIEF", frm: str = "user:informant"):
    delivery_id, _event = news.deliver_variant(
        variant_id=variant_id,
        to_player_id=to_player,
        from_actor_id=frm,
        visibility_level="NORMAL",
        delivery_reason=reason,
        now=at,
    )
    return delivery_id


def _count(table: str) -> int:
    if table.startswith("news_evidence"):
        evidence_db.ensure_schema()
    row = get_connection().execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()
    return int(row[0])


def _count_if_exists(table: str) -> int:
    row = get_connection().execute(
        "SELECT COUNT(*) AS n FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    if int(row[0]) == 0:
        return 0
    return _count(table)


def _texts(result: dict) -> str:
    return json.dumps(result, ensure_ascii=False, sort_keys=True)


# ---------------------------------------------------------------------------
# 1. Reference access matrix
# ---------------------------------------------------------------------------


def test_reference_access_matrix_and_no_existence_leak(env):
    env.new_room()
    env.set_time(T0)
    news = _news()
    svc = NewsEvidenceService(event_store=SqliteEventStore())

    # Private inbox delivery: only the recipient may reference the version.
    card1, v1 = _mk_card(news, actor="user:informant", text="private leak: training schedule")
    delivery_id = _deliver(news, v1, "user:b")
    res = svc.reference_variant("user:b", variant_id=v1, card_id=card1)
    assert res["ok"] is True and res["status"] == "OK"
    item = res["item"]
    assert item["permission_basis"] == ["INBOX"]
    assert item["permissions"] == {
        "read": True,
        "hold": True,
        "formal_verification": True,
        "contract_reference": True,
        "public_disclosure": False,
        "resale": False,
    }
    assert item["visibility_class"] == "PRIVATE"
    assert item["snapshot"]["source_class"] == "PRIVATE_INTEL"
    assert item["obtained_at"] == T0
    assert item["disclosed_at"] is None
    assert item["snapshot"]["text"] == "private leak: training schedule"
    assert len(item["content_digest"]) == 64
    by_delivery = svc.reference_variant("user:b", delivery_id=delivery_id)
    assert by_delivery["ok"] and by_delivery["item"]["version_id"] == v1

    # Unrelated player / public observer / wrong delivery: generic denial.
    missing = str(uuid4())
    for observer in ("user:mallory", "public"):
        denied = svc.reference_variant(observer, variant_id=v1)
        assert denied["ok"] is False and denied["status"] == "UNAUTHORIZED"
        assert "private leak" not in _texts(denied) and card1 not in _texts(denied)
        missing_res = svc.reference_variant(observer, variant_id=missing)
        assert missing_res["status"] == "UNAUTHORIZED"
        assert _texts(denied) == _texts(missing_res)  # same generic shape: no existence probe
    assert svc.reference_variant("user:mallory", delivery_id=delivery_id)["status"] == "UNAUTHORIZED"

    # Purchase: ownership + PURCHASED delivery; resale and disclosure rights follow ownership.
    card2, v2 = _mk_card(news, actor="user:informant", text="purchased intel: payment ledger")
    news.grant_ownership(card_id=card2, to_user_id="user:buyer", granter_id="user:informant", now=T0)
    _deliver(news, v2, "user:buyer", reason="PURCHASED")
    bought = svc.reference_variant("user:buyer", variant_id=v2)
    assert bought["ok"] is True
    assert set(bought["item"]["permission_basis"]) == {"OWNERSHIP", "INBOX", "PURCHASED"}
    assert bought["item"]["permissions"]["resale"] is True
    assert bought["item"]["permissions"]["public_disclosure"] is True
    assert svc.reference_variant("user:mallory", variant_id=v2)["status"] == "UNAUTHORIZED"
    assert svc.reference_variant("user:b", variant_id=v2)["status"] == "UNAUTHORIZED"

    # Ownership without a delivery: owner may reference; transferring ownership ends it.
    card3, v3 = _mk_card(news, actor="user:informant", text="owned intel: route plan")
    news.grant_ownership(card_id=card3, to_user_id="user:owner", granter_id="user:informant", now=T0)
    owned = svc.reference_variant("user:owner", variant_id=v3)
    assert owned["ok"] is True and owned["item"]["permission_basis"] == ["OWNERSHIP"]
    assert owned["item"]["permissions"]["resale"] is True
    assert owned["item"]["obtained_at"] == T0
    news.transfer_ownership(card_id=card3, from_user_id="user:owner", to_user_id="user:newowner", transferred_by="user:owner", now=T1)
    assert svc.reference_variant("user:owner", variant_id=v3)["status"] == "UNAUTHORIZED"
    new_owner = svc.reference_variant("user:newowner", variant_id=v3)
    assert new_owner["ok"] is True and new_owner["item"]["permission_basis"] == ["OWNERSHIP"]
    assert new_owner["item"]["permissions"]["resale"] is True

    # Missing version: only a holder gets VERSION_NOT_FOUND; strangers get generic denial.
    assert svc.reference_variant("user:newowner", variant_id=missing, card_id=card3)["status"] == "VERSION_NOT_FOUND"
    assert svc.reference_variant("user:mallory", variant_id=missing, card_id=card3)["status"] == "UNAUTHORIZED"
    # Cross-card confusion never leaks the other card's existence: from card3's owner's view the
    # requested version of card3 simply does not exist (same answer for card1's v1 and a random id).
    assert svc.reference_variant("user:newowner", variant_id=v1, card_id=card3)["status"] == "VERSION_NOT_FOUND"
    # A card owner asking for a version that belongs to another card gets VERSION_NOT_FOUND only
    # when the requested card is theirs; variant v2 belonging to card2 is not visible to them.
    assert svc.reference_variant("user:newowner", variant_id=v2, card_id=card3)["status"] == "VERSION_NOT_FOUND"

    # Public broadcast: public read access, no private hold/resale.
    news.follow(follower_id="user:b", followee_id="user:informant")
    card4, v4 = _mk_card(news, actor="user:informant", text="public report: port closure")
    news.broadcast_variant(
        variant_id=v4, channel="GLOBAL_MANDATORY", visibility_level="NORMAL", actor_id="user:informant", now=T1
    )
    public_read = svc.reference_variant("public", variant_id=v4)
    assert public_read["ok"] and public_read["item"]["permission_basis"] == ["PUBLIC_BROADCAST"]
    assert public_read["item"]["visibility_class"] == "PUBLIC"
    assert public_read["item"]["permissions"] == {
        "read": True,
        "hold": False,
        "formal_verification": True,
        "contract_reference": True,
        "public_disclosure": True,
        "resale": False,
    }
    assert public_read["item"]["disclosed_at"] == T1
    assert public_read["item"]["snapshot"]["public_first_at"] == T1
    assert public_read["item"]["snapshot"]["source_class"] == "PUBLIC_REPORT"
    # A BROADCAST delivery to user:b is a public-distribution receipt, not a private hold.
    b_public = svc.reference_variant("user:b", variant_id=v4)
    assert b_public["ok"] and b_public["item"]["permission_basis"] == ["PUBLIC_BROADCAST"]
    assert b_public["item"]["permissions"]["hold"] is False
    assert svc.reference_variant("user:mallory", variant_id=v4)["ok"] is True

    # Formal announcement classification: a broadcast DISCLOSURE is a formal announcement.
    card5, v5 = _mk_card(news, actor="system", text="formal notice: dividend", kind="DISCLOSURE")
    news.broadcast_variant(
        variant_id=v5, channel="GLOBAL_MANDATORY", visibility_level="NORMAL", actor_id="system", now=T2
    )
    notice = svc.reference_variant("user:mallory", variant_id=v5)
    assert notice["ok"] and notice["item"]["snapshot"]["source_class"] == "FORMAL_ANNOUNCEMENT"


# ---------------------------------------------------------------------------
# 2. Same-source retellings / corrections / explicit grouping
# ---------------------------------------------------------------------------


def test_same_source_retellings_corrections_grouped_not_independent(env):
    env.new_room()
    env.set_time(T0)
    news = _news()
    svc = NewsEvidenceService(event_store=SqliteEventStore())

    card1, v1 = _mk_card(news, actor="user:informant", text="original: training session booked")
    v2, _ = news.emit_variant(
        card_id=card1, author_id="user:reporter", text="retelling: training session booked", parent_variant_id=v1, now=T0
    )
    v3, _ = news.mutate_variant(
        parent_variant_id=v1, editor_id="user:informant", new_text="correction: training was a workshop", now=T0
    )
    card2, v4 = _mk_card(news, actor="user:informant2", text="independent: payment receipt note")
    for vid in (v1, v2, v3, v4):
        _deliver(news, vid, "user:b")

    assert svc.reference_variant("user:b", variant_id=v1)["item"]["snapshot"]["version_relation"] == "original"
    assert svc.reference_variant("user:b", variant_id=v2)["item"]["snapshot"]["version_relation"] == "retelling"
    assert svc.reference_variant("user:b", variant_id=v3)["item"]["snapshot"]["version_relation"] == "correction"

    all_same = svc.build_pack(
        "user:b",
        items=[
            {"variant_id": v1, "label": "original"},
            {"variant_id": v2, "label": "retelling"},
            {"variant_id": v3, "label": "correction"},
            {"variant_id": v4, "label": "independent receipt note"},
        ],
        purpose="DISPUTE",
        title="same-source vs independent",
    )
    assert all_same["ok"] is True
    pack = all_same["pack"]
    assert pack["item_count"] == 4
    assert pack["source_group_count"] == 2 and pack["independent_group_count"] == 2
    assert all_same["dedupe"] == {
        "total_items": 4,
        "unique_source_groups": 2,
        "duplicate_items": 2,
        "independent_group_count": 2,
    }
    groups = {g["source_group"]: g for g in all_same["source_groups"]}
    assert groups[f"news:{card1}"]["item_ids"] and len(groups[f"news:{card1}"]["item_ids"]) == 3
    assert len(groups[f"news:{card2}"]["item_ids"]) == 1
    trace = svc.trace_pack(pack["pack_id"], "user:b")
    assert trace["ok"] is True
    assert trace["corroboration"]["independent_group_count"] == 2
    assert trace["corroboration"]["independent_corroboration"] is True
    assert trace["corroboration"]["same_source_item_count"] == 2
    assert trace["facts_established"] == []
    assert trace["evidence_status"] == "AVAILABLE"
    # All three variants of one card remain one source group; the original is still intact.
    v1_item = next(i for i in trace["items"] if i["version_id"] == v1)
    assert v1_item["content_digest"] == svc.reference_variant("user:b", variant_id=v1)["item"]["content_digest"]
    assert v1_item["source_check"]["digest_match"] is True
    assert v1_item["source_check"]["later_versions"]  # retelling/correction reported, not substituted

    # Same-source-only pack: one independent group, explicit corroboration warning.
    same_only = svc.build_pack(
        "user:b", items=[{"variant_id": v1}, {"variant_id": v2}, {"variant_id": v3}], purpose="DISPUTE", title="same only"
    )
    assert same_only["ok"] is True
    assert same_only["dedupe"]["unique_source_groups"] == 1
    assert same_only["dedupe"]["duplicate_items"] == 2
    assert same_only["pack"]["independent_group_count"] == 1
    trace_same = svc.trace_pack(same_only["pack"]["pack_id"], "user:b")
    assert trace_same["corroboration"]["independent_corroboration"] is False
    assert trace_same["corroboration"]["warning"] == "same_source_only_or_single_source"

    # Explicit origin group can merge two different cards known to stem from one notice.
    merged = svc.build_pack(
        "user:b",
        items=[
            {"variant_id": v1, "source_group": "notice-42"},
            {"variant_id": v4, "source_group": "notice-42"},
        ],
        purpose="DISPUTE",
        title="explicit same-source",
    )
    assert merged["ok"] is True
    assert merged["dedupe"]["unique_source_groups"] == 1
    for item in merged["items"]:
        assert item["source_group"] == "explicit:notice-42"
        assert item["source_group_source"] == "explicit"

    # A correction created after a pack is built never silently replaces the referenced version.
    card3, v5 = _mk_card(news, actor="user:informant2", text="version before correction")
    _deliver(news, v5, "user:b")
    late = svc.build_pack("user:b", items=[{"variant_id": v5}], purpose="DISPUTE", title="before correction")
    assert late["ok"] is True
    v6, _ = news.mutate_variant(parent_variant_id=v5, editor_id="user:informant2", new_text="corrected later", now=T2)
    late_trace = svc.trace_pack(late["pack"]["pack_id"], "user:b")
    late_item = late_trace["items"][0]
    assert late_item["version_id"] == v5
    assert late_item["snapshot"]["text"] == "version before correction"
    assert late_item["source_check"]["digest_match"] is True
    assert late_item["source_check"]["has_later_version"] is True
    assert [lv["variant_id"] for lv in late_item["source_check"]["later_versions"]] == [v6]
    assert late_item["source_check"]["later_versions"][0]["relation"] == "correction"


# ---------------------------------------------------------------------------
# 3. Declarations are statements, never facts
# ---------------------------------------------------------------------------


def test_false_declaration_is_statement_material_not_a_fact(env):
    env.new_room()
    env.set_time(T0)
    news = _news()
    svc = NewsEvidenceService(event_store=SqliteEventStore())
    card, vid = _mk_card(news, actor="user:informant", text="payment record seen at day 150")
    _deliver(news, vid, "user:b")

    facts_before = (_count_if_exists("company_facts"), _count_if_exists("world_fact_records"))
    decl = svc.declare("user:b", text="I never saw any training; it was ordinary support.", declared_at=T0, subject_ref="user:subject")
    assert decl["ok"] is True and decl["idempotent"] is False
    declaration_id = decl["declaration"]["declaration_id"]
    item = decl["item"]
    assert item["assertion_only"] is True
    assert item["snapshot"]["assertion_only"] is True and item["snapshot"]["not_a_fact"] is True
    assert item["snapshot"]["assertion"]["declared_by"] == "user:b"
    assert item["snapshot"]["text"].startswith("I never saw")
    # Replay with a business key is idempotent; a different statement under the same key conflicts.
    keyed = svc.declare("user:b", text="statement A", declared_at=T0, request_key="decl-1")
    assert keyed["ok"] and keyed["idempotent"] is False
    replay = svc.declare("user:b", text="statement A", declared_at=T0, request_key="decl-1")
    assert replay["ok"] and replay["idempotent"] is True
    assert replay["declaration"]["declaration_id"] == keyed["declaration"]["declaration_id"]
    conflict = svc.declare("user:b", text="statement B", declared_at=T0, request_key="decl-1")
    assert conflict["status"] == "CONFLICT"
    # Only the declarant may record a declaration; nobody else may reference it.
    assert svc.declare("user:b", text="forged", declared_by="user:subject")["status"] == "UNAUTHORIZED"
    assert svc.reference_declaration("user:mallory", declaration_id=declaration_id)["status"] == "UNAUTHORIZED"
    assert svc.reference_declaration("user:b", declaration_id=declaration_id)["ok"] is True

    draft_note = svc.declare("user:b", text="working hypothesis: consultant was a wrapper", declared_at=T0)
    pack = svc.build_pack(
        "user:b",
        items=[
            {"variant_id": vid, "label": "payment intel"},
            {"kind": "declaration", "declaration_id": declaration_id, "label": "false statement"},
            {"kind": "declaration", "declaration_id": draft_note["declaration"]["declaration_id"], "draft": True},
        ],
        purpose="DISPUTE",
        title="statement vs fact",
    )
    assert pack["ok"] is True
    trace = svc.trace_pack(pack["pack"]["pack_id"], "user:b")
    assert trace["facts_established"] == []
    assert trace["truth_status"] == "NOT_ADJUDICATED"
    assert set(trace["assertion_only_item_ids"]) == {
        next(i["item_id"] for i in pack["items"] if i["version_id"] == declaration_id),
        next(i["item_id"] for i in pack["items"] if i["version_id"] == draft_note["declaration"]["declaration_id"]),
    }
    assertions = {a["declared_by"]: a for a in trace["assertions"]}
    assert "user:b" in assertions and assertions["user:b"]["assertion_only"] is True
    assert assertions["user:b"]["adjudicated"] is False
    assert any(a["text"].startswith("I never saw") for a in trace["assertions"])
    # Drafts stay in the pack, marked draft; they are never assertion evidence for a case manifest.
    draft_item = next(i for i in pack["items"] if i["draft"] is True)
    assert draft_item["sharing"] == "WITHHOLD"
    # Neither building nor tracing the pack wrote any world/company fact.
    facts_after = (_count_if_exists("company_facts"), _count_if_exists("world_fact_records"))
    assert facts_after == facts_before


# ---------------------------------------------------------------------------
# 4. Independent display / disclosure / resale rights + explicit scoped disclosure
# ---------------------------------------------------------------------------


def test_display_disclosure_resale_rights_are_independent_and_scoped(env):
    env.new_room()
    env.set_time(T0)
    news = _news()
    svc = NewsEvidenceService(event_store=SqliteEventStore())

    card, vid = _mk_card(news, actor="user:informant", text="private intel: vendor payment")
    news.grant_ownership(card_id=card, to_user_id="user:owner", granter_id="user:informant", now=T0)
    _deliver(news, vid, "user:b")
    event_count = _count("events")
    ownership_before = _count("news_ownership")
    deliveries_before = _count("news_deliveries")

    # Recipient (inbox only) can hold, submit and bind by right, but cannot disclose publicly or resell.
    recipient = svc.reference_variant("user:b", variant_id=vid)["item"]
    assert recipient["permission_basis"] == ["INBOX"]
    assert recipient["permissions"]["public_disclosure"] is False
    assert recipient["permissions"]["resale"] is False
    pack_b = svc.build_pack("user:b", items=[{"variant_id": vid}], purpose="DISPUTE", title="recipient pack")
    assert pack_b["ok"] is True and pack_b["items"][0]["sharing"] == "CASE"
    assert svc.get_pack(pack_b["pack"]["pack_id"], "user:mallory")["status"] == "UNAUTHORIZED"
    assert svc.trace_pack(pack_b["pack"]["pack_id"], "user:mallory")["status"] == "UNAUTHORIZED"
    assert svc.disclose(pack_b["pack"]["pack_id"], actor_id="user:b", scope_type="PUBLIC")["status"] == "UNAUTHORIZED"
    with pytest.raises(ValueError):
        news.transfer_ownership(card_id=card, from_user_id="user:b", to_user_id="user:mallory", transferred_by="user:b", now=T1)

    # Owner can explicitly disclose selected items under scopes; a draft stays a working paper.
    owner = svc.reference_variant("user:owner", variant_id=vid)["item"]
    assert owner["permissions"]["public_disclosure"] is True and owner["permissions"]["resale"] is True
    draft = svc.declare("user:owner", text="owner working note: check the vendor", declared_at=T0)
    pack_e = svc.build_pack(
        "user:owner",
        items=[
            {"variant_id": vid, "label": "vendor payment"},
            {"kind": "declaration", "declaration_id": draft["declaration"]["declaration_id"], "label": "working note", "draft": True},
        ],
        purpose="DISPUTE",
        title="owner pack",
    )
    assert pack_e["ok"] is True
    item_id = next(i["item_id"] for i in pack_e["items"] if i["kind"] == "news_variant")
    draft_id = next(i["item_id"] for i in pack_e["items"] if i["kind"] == "declaration")
    assert svc.disclose(pack_e["pack"]["pack_id"], actor_id="user:owner", scope_type="PUBLIC")["ok"] is True
    public_view = svc.get_pack(pack_e["pack"]["pack_id"], "user:mallory")
    assert public_view["ok"] is True and public_view["view"] == "DISCLOSED_PARTIAL"
    assert public_view["redacted"] is True and public_view["partial"] is True
    assert [i["item_id"] for i in public_view["items"]] == [item_id]
    assert "item_count" not in public_view["pack"] and "hidden_item_ids" not in public_view
    assert public_view["facts_established"] == []
    assert "working note" not in _texts(public_view)
    # A draft can only be released by an explicit item selection and never by default.
    readers = svc.disclose(
        pack_e["pack"]["pack_id"], actor_id="user:owner", scope_type="READERS", reader_ids=["user:reader"], item_ids=[draft_id]
    )
    assert readers["ok"] is True and readers["disclosed_item_ids"] == [draft_id]
    reader_view = svc.get_pack(pack_e["pack"]["pack_id"], "user:reader")
    assert {i["item_id"] for i in reader_view["items"]} == {item_id, draft_id}
    assert svc.get_pack(pack_e["pack"]["pack_id"], "user:mallory")["items"][0]["item_id"] == item_id
    # The disclosure record keeps the base draft (what was released, what stayed hidden).
    trace = svc.trace_pack(pack_e["pack"]["pack_id"], "user:owner")
    assert len(trace["disclosures"]) == 2
    public_record = next(d for d in trace["disclosures"] if d["scope_type"] == "PUBLIC")
    assert public_record["base_pack_digest"] == pack_e["pack"]["pack_digest"]
    assert public_record["base_draft"]["disclosed_item_ids"] == [item_id]
    assert public_record["base_draft"]["hidden_item_ids"] == [draft_id]
    assert public_record["base_draft"]["hidden_item_count"] == 1
    # Replay is idempotent; the same key with different items conflicts.
    replay = svc.disclose(pack_e["pack"]["pack_id"], actor_id="user:owner", scope_type="READERS", reader_ids=["user:reader"], item_ids=[draft_id])
    assert replay["ok"] and replay["idempotent"] is True
    assert replay["disclosure"]["disclosure_id"] == readers["disclosure"]["disclosure_id"]
    conflict = svc.disclose(
        pack_e["pack"]["pack_id"], actor_id="user:owner", scope_type="READERS", reader_ids=["user:reader"], item_ids=[item_id], request_key=readers["disclosure"]["request_key"]
    )
    assert conflict["status"] == "CONFLICT"

    # Resale: ownership moves to the new owner; the old owner's pack remains readable/historical,
    # but the old owner loses new reference and new disclosure rights for that private intel.
    news.transfer_ownership(card_id=card, from_user_id="user:owner", to_user_id="user:newowner", transferred_by="user:owner", now=T1)
    assert svc.reference_variant("user:owner", variant_id=vid)["status"] == "UNAUTHORIZED"
    assert svc.reference_variant("user:newowner", variant_id=vid)["ok"] is True
    old_pack = svc.get_pack(pack_e["pack"]["pack_id"], "user:owner")
    assert old_pack["ok"] is True and old_pack["view"] == "OWNER"
    old_trace = svc.trace_pack(pack_e["pack"]["pack_id"], "user:owner")
    checked = next(i for i in old_trace["items"] if i["item_id"] == item_id)
    assert checked["source_check"]["source_status"] == "UNAUTHORIZED"
    assert checked["snapshot"]["text"] == "private intel: vendor payment"  # snapshot retained verbatim
    assert svc.disclose(pack_e["pack"]["pack_id"], actor_id="user:owner", scope_type="PUBLIC", item_ids=[item_id])["status"] == "UNAUTHORIZED"
    # The earlier explicit PUBLIC disclosure is not retroactively erased.
    assert svc.get_pack(pack_e["pack"]["pack_id"], "user:mallory")["ok"] is True
    # New owner can build its own pack and disclose.
    pack_n = svc.build_pack("user:newowner", items=[{"variant_id": vid}], purpose="DISPUTE", title="new owner pack")
    assert pack_n["ok"] is True and pack_n["items"][0]["permission_basis"] == ["OWNERSHIP"]
    assert svc.disclose(pack_n["pack"]["pack_id"], actor_id="user:newowner", scope_type="PUBLIC")["ok"] is True

    # Submission/binding/disclosure did not move ownership or inbox copies.
    assert _count("news_ownership") == ownership_before
    assert _count("news_deliveries") == deliveries_before
    # The events table only gained the ownership transfer; evidence operations added no events.
    assert _count("events") == event_count + 1


# ---------------------------------------------------------------------------
# 5. Contract historical-version bindings
# ---------------------------------------------------------------------------


def test_contract_bindings_are_immutable_version_snapshots_and_lock_after_signing(env):
    env.new_room()
    env.set_time(T1)
    news = _news()
    contracts = ContractService(SqliteEventStore())
    svc = NewsEvidenceService(event_store=SqliteEventStore())

    card, v1 = _mk_card(news, actor="user:b", text="original version: payment was for training", at=T1)
    _deliver(news, v1, "user:b", at=T1, frm="user:b")
    news.grant_ownership(card_id=card, to_user_id="user:b", granter_id="user:b", now=T1)

    def _contract(terms: dict, title: str) -> str:
        return contracts.create_contract(
            kind="SERVICE",
            title=title,
            terms=terms,
            parties=["user:b", "user:x"],
            required_signers=["user:b", "user:x"],
            actor_id="user:b",
        )

    cid = _contract({"note": "v1", "evidence_policy": "pinned"}, "evidence reference v1")
    pack1 = svc.build_pack("user:b", items=[{"variant_id": v1, "label": "original training record"}], purpose="CONTRACT", contract_id=cid, title="contract pack v1")
    assert pack1["ok"] is True
    item1 = pack1["items"][0]
    events_before_bind = _count("events")

    bound = svc.bind_to_contract(cid, actor_id="user:b", pack_id=pack1["pack"]["pack_id"])
    assert bound["ok"] is True and bound["status"] == "OK"
    assert bound["contract_status"] == "DRAFT" and bound["locked"] is False
    assert bound["idempotent"] is False and len(bound["created_binding_ids"]) == 1
    assert bound["terms_digest"] == contract_terms_digest({"note": "v1", "evidence_policy": "pinned"})
    ce = svc.get_contract_evidence(cid, actor_id="user:b")
    assert ce["ok"] is True and len(ce["bindings"]) == 1
    binding = ce["bindings"][0]
    assert binding["version_id"] == v1 and binding["variant_id"] == v1 and binding["card_id"] == card
    assert binding["content_digest"] == item1["content_digest"]
    assert binding["source_group"] == f"news:{card}"
    assert binding["obtained_at"] == T1
    assert binding["bound_at"] == T1
    assert binding["binding_seq"] == 1 and binding["supersedes_binding_id"] is None
    assert binding["terms_binding"]["status"] == "MATCH"
    assert binding["content_visible"] is True and binding["content_source"] == "OWNER"
    assert binding["snapshot"]["text"] == "original version: payment was for training"
    assert ce["locked"] is False
    assert _count("events") == events_before_bind  # binding only writes evidence tables

    # Idempotent replay.
    bound2 = svc.bind_to_contract(cid, actor_id="user:b", pack_id=pack1["pack"]["pack_id"])
    assert bound2["ok"] and bound2["idempotent"] is True and bound2["created_binding_ids"] == []
    ce = svc.get_contract_evidence(cid, actor_id="user:b")
    assert ce["all_bindings_count"] == 1

    # Counterparty X sees the referenced version/digest/source group but not private content yet.
    ce_x = svc.get_contract_evidence(cid, actor_id="user:x")
    assert ce_x["ok"] is True
    bx = ce_x["bindings"][0]
    assert bx["version_id"] == v1 and bx["content_digest"] == item1["content_digest"]
    assert bx["content_visible"] is False and bx["snapshot"] is None and bx["item"] is None
    assert "permission_basis" not in bx and "label" not in bx and "training" not in _texts(ce_x)
    assert svc.get_pack(pack1["pack"]["pack_id"], "user:x")["status"] == "UNAUTHORIZED"
    assert svc.bind_to_contract(cid, actor_id="user:x", pack_id=pack1["pack"]["pack_id"])["status"] == "UNAUTHORIZED"
    assert svc.get_contract_evidence(cid, actor_id="user:mallory")["status"] == "UNAUTHORIZED"
    assert svc.bind_to_contract(cid, actor_id="user:mallory", pack_id=pack1["pack"]["pack_id"])["status"] == "UNAUTHORIZED"

    # Explicit CONTRACT-scope disclosure reveals the content to contract parties only.
    disclosed = svc.disclose(pack1["pack"]["pack_id"], actor_id="user:b", scope_type="CONTRACT", scope_ref=cid, item_ids=[item1["item_id"]])
    assert disclosed["ok"] is True
    ce_x = svc.get_contract_evidence(cid, actor_id="user:x")
    bx = ce_x["bindings"][0]
    assert bx["content_visible"] is True and bx["content_source"] == "CONTRACT_DISCLOSURE"
    assert bx["snapshot"]["text"] == "original version: payment was for training"
    x_pack_view = svc.get_pack(pack1["pack"]["pack_id"], "user:x")
    assert x_pack_view["ok"] and x_pack_view["view"] == "DISCLOSED_PARTIAL"
    assert [i["item_id"] for i in x_pack_view["items"]] == [item1["item_id"]]
    assert svc.get_pack(pack1["pack"]["pack_id"], "user:mallory")["status"] == "UNAUTHORIZED"

    # A correction becomes a new version; it never substitutes the bound version.
    env.set_time(T2)
    v2, _ = news.mutate_variant(parent_variant_id=v1, editor_id="user:b", new_text="corrected version: payment was for materials", now=T2)
    pack2 = svc.build_pack("user:b", items=[{"variant_id": v2, "label": "corrected training record"}], purpose="CONTRACT", contract_id=cid, title="contract pack v2")
    assert pack2["ok"] is True

    # Signing locks the reference set: neither a new version nor any change is accepted.
    contracts.sign_contract(contract_id=cid, signer="user:b")
    assert str(contracts.get_contract(contract_id=cid)["status"]) == "DRAFT"
    contracts.sign_contract(contract_id=cid, signer="user:x")
    assert str(contracts.get_contract(contract_id=cid)["status"]) == "SIGNED"
    locked = svc.bind_to_contract(cid, actor_id="user:b", pack_id=pack2["pack"]["pack_id"])
    assert locked["ok"] is False and locked["status"] == "CONTRACT_LOCKED"
    assert locked["contract_status"] == "SIGNED"
    assert locked["blocked_items"][0]["evidence_key"] == f"news:card:{card}:variant:{v2}"
    still = svc.get_contract_evidence(cid, actor_id="user:x")
    assert [b["version_id"] for b in still["bindings"]] == [v1]
    assert [b["content_digest"] for b in still["bindings"]] == [item1["content_digest"]]
    assert still["all_bindings_count"] == 1 and still["locked"] is True
    assert still["bindings"][0]["snapshot"]["text"] == "original version: payment was for training"
    # Replaying the already-bound identical reference after signing is idempotent, not a change.
    replay = svc.bind_to_contract(cid, actor_id="user:b", pack_id=pack1["pack"]["pack_id"])
    assert replay["ok"] is True and replay["idempotent"] is True

    # A different contract can bind the corrected version; the old contract keeps its history.
    cid2 = _contract({"note": "v2", "evidence_policy": "pinned"}, "evidence reference v2")
    bound_new = svc.bind_to_contract(cid2, actor_id="user:b", pack_id=pack2["pack"]["pack_id"])
    assert bound_new["ok"] is True
    new_ce = svc.get_contract_evidence(cid2, actor_id="user:b")
    assert [b["version_id"] for b in new_ce["bindings"]] == [v2]
    assert new_ce["bindings"][0]["content_digest"] == pack2["items"][0]["content_digest"]
    old_ce = svc.get_contract_evidence(cid, actor_id="user:b")
    assert [b["version_id"] for b in old_ce["bindings"]] == [v1]

    # While DRAFT, a changed terms digest is visible and an explicit new binding supersedes the old one.
    cid3 = _contract({"note": "terms-A"}, "terms binding")
    bound3 = svc.bind_to_contract(cid3, actor_id="user:b", pack_id=pack1["pack"]["pack_id"])
    assert bound3["ok"] is True
    contracts.update_contract_terms(contract_id=cid3, terms={"note": "terms-B"}, actor_id="user:b")
    stale = svc.get_contract_evidence(cid3, actor_id="user:b")
    assert stale["bindings"][0]["terms_binding"]["status"] == "TERMS_CHANGED"
    assert stale["terms_digest"] == contract_terms_digest({"note": "terms-B"})
    rebound = svc.bind_to_contract(cid3, actor_id="user:b", pack_id=pack1["pack"]["pack_id"])
    assert rebound["ok"] is True and rebound["idempotent"] is False and len(rebound["created_binding_ids"]) == 1
    fresh = svc.get_contract_evidence(cid3, actor_id="user:b")
    assert fresh["all_bindings_count"] == 2
    assert len(fresh["bindings"]) == 1
    eff = fresh["bindings"][0]
    assert eff["binding_seq"] == 2 and eff["supersedes_binding_id"] is not None
    assert eff["terms_binding"]["status"] == "MATCH"
    assert eff["terms_digest"] == contract_terms_digest({"note": "terms-B"})
    assert fresh["superseded_binding_ids"] == [bound3["created_binding_ids"][0]]
    # A second version may be added while DRAFT; the first version stays referenced (not replaced).
    added = svc.bind_to_contract(cid3, actor_id="user:b", pack_id=pack2["pack"]["pack_id"])
    assert added["ok"] is True
    both = svc.get_contract_evidence(cid3, actor_id="user:b")
    assert {b["version_id"] for b in both["bindings"]} == {v1, v2}
    assert both["all_bindings_count"] == 3

    # Draft working papers can never be referenced by a contract.
    draft_decl = svc.declare("user:b", text="draft contract note", declared_at=T2)
    pack_draft = svc.build_pack("user:b", items=[{"kind": "declaration", "declaration_id": draft_decl["declaration"]["declaration_id"], "draft": True}], purpose="CONTRACT", title="draft only")
    assert pack_draft["ok"] is True
    draft_item_id = pack_draft["items"][0]["item_id"]
    assert svc.bind_to_contract(cid3, actor_id="user:b", pack_id=pack_draft["pack"]["pack_id"], item_ids=[draft_item_id])["status"] == "INVALID"
    assert svc.bind_to_contract(cid3, actor_id="user:b", pack_id=pack_draft["pack"]["pack_id"])["status"] == "INSUFFICIENT_EVIDENCE"


# ---------------------------------------------------------------------------
# 6. Structured secretary retrieval (holdings + evidence packs)
# ---------------------------------------------------------------------------


def test_structured_search_for_holdings_and_evidence_packs(env):
    env.new_room()
    env.set_time(T0)
    news = _news()
    svc = NewsEvidenceService(event_store=SqliteEventStore())

    # Owned card: root + retelling; inbox card from an informant; authored declaration.
    card_a, a1 = _mk_card(news, actor="user:b", text="owned intel A")
    a2, _ = news.emit_variant(card_id=card_a, author_id="user:b", text="owned intel A retold", parent_variant_id=a1, now=T0)
    news.grant_ownership(card_id=card_a, to_user_id="user:b", granter_id="user:b", now=T0)
    card_b, b1 = _mk_card(news, actor="user:informant", text="inbox intel B")
    _deliver(news, b1, "user:b")
    decl = svc.declare("user:b", text="my own working statement", declared_at=T0)

    holdings = svc.search_holdings("user:b")
    assert holdings["ok"] is True
    by_version = {h["version_id"]: h for h in holdings["holdings"]}
    assert {a1, a2, b1}.issubset(by_version)
    # Ownership opens the root version only; the author's own retelling is
    # readable through authorship, not through card ownership.
    assert "OWNERSHIP" in by_version[a1]["basis"]
    assert "AUTHOR" in by_version[a2]["basis"]
    assert "OWNERSHIP" not in by_version[a2]["basis"]
    assert by_version[a1]["source_group"] == by_version[a2]["source_group"] == f"news:{card_a}"
    assert by_version[b1]["basis"] == ["INBOX"] and by_version[b1]["source_group"] == f"news:{card_b}"
    owned_only = svc.search_holdings("user:b", basis="OWNERSHIP")
    assert {h["version_id"] for h in owned_only["holdings"]} == {a1}
    inbox_only = svc.search_holdings("user:b", basis="INBOX")
    assert {h["version_id"] for h in inbox_only["holdings"]} == {b1}
    assert svc.search_holdings("user:b", source_group=f"news:{card_b}")["count"] == 1
    assert svc.search_holdings("user:b", card_id=card_a, variant_id=a2)["count"] == 1
    assert svc.search_holdings("user:mallory")["count"] == 0
    assert svc.search_holdings("public")["status"] == "UNAUTHORIZED"
    # Time window uses the economic delivery/ownership time, not wall clock.
    assert svc.search_holdings("user:b", since=T1)["count"] == 0

    pack_case = svc.build_pack(
        "user:b",
        items=[
            {"variant_id": a1, "label": "owned root"},
            {"variant_id": a2, "label": "owned retelling", "sharing": "REVIEWER_ONLY"},
            {"variant_id": b1, "label": "inbox intel", "sharing": "REVIEWER_ONLY"},
            {"kind": "declaration", "declaration_id": decl["declaration"]["declaration_id"], "label": "draft note", "draft": True},
        ],
        purpose="CASE",
        case_id="case-search",
        title="case pack",
    )
    pack_contract = svc.build_pack(
        "user:b", items=[{"variant_id": b1, "label": "contract copy"}], purpose="CONTRACT", contract_id="con-search", title="contract pack"
    )
    assert pack_case["ok"] and pack_contract["ok"]
    case_pid = pack_case["pack"]["pack_id"]
    contract_pid = pack_contract["pack"]["pack_id"]

    # Case and contract targeting, kind, source group, version, basis, assertion and draft filters.
    by_case = svc.list_my_evidence("user:b", case_id="case-search")
    assert [p["pack_id"] for p in by_case["packs"]] == [case_pid]
    by_contract = svc.list_my_evidence("user:b", contract_id="con-search")
    assert [p["pack_id"] for p in by_contract["packs"]] == [contract_pid]
    inbox_items = svc.list_my_evidence("user:b", case_id="case-search", permission_basis="INBOX")
    assert [i["version_id"] for i in inbox_items["items"]] == [b1]
    root_items = svc.list_my_evidence("user:b", case_id="case-search", version_id=a1)
    assert len(root_items["items"]) == 1 and root_items["items"][0]["kind"] == "news_variant"
    assert svc.list_my_evidence("user:b", source_group=f"news:{card_a}")["total_items"] == 2
    decl_items = svc.list_my_evidence("user:b", case_id="case-search", kind="declaration", assertion_only=True)
    assert len(decl_items["items"]) == 1 and decl_items["items"][0]["draft"] is True
    assert svc.list_my_evidence("user:b", case_id="case-search", include_drafts=False, kind="declaration")["total_items"] == 0
    no_content = svc.list_my_evidence("user:b", case_id="case-search", version_id=a1)
    assert "snapshot" not in no_content["items"][0]
    with_content = svc.list_my_evidence("user:b", case_id="case-search", version_id=a1, include_content=True)
    assert with_content["items"][0]["snapshot"]["text"] == "owned intel A"
    assert svc.list_my_evidence("user:b", case_id="case-search", disclosure="PUBLIC")["total_items"] == 0
    assert svc.list_my_evidence("user:b", disclosure="NONE")["total_items"] == 5  # 4 case pack items + 1 contract item
    assert svc.list_my_evidence("user:mallory")["total_items"] == 0
    # Limit is respected.
    limited = svc.list_my_evidence("user:b", limit=1)
    assert limited["total_items"] == 1 and len(limited["items"]) == 1
    # Public disclosure state is reflected in retrieval, and drafts stay owner-only.
    assert svc.disclose(case_pid, actor_id="user:b", scope_type="PUBLIC", item_ids=[pack_case["items"][0]["item_id"]])["ok"] is True
    public_items = svc.list_my_evidence("user:b", case_id="case-search", disclosure="PUBLIC")
    assert [i["version_id"] for i in public_items["items"]] == [a1]
    remaining_none = svc.list_my_evidence("user:b", case_id="case-search", disclosure="NONE")
    assert {i["version_id"] for i in remaining_none["items"]} == {a2, b1, decl["declaration"]["declaration_id"]}


# ---------------------------------------------------------------------------
# 7. Idempotency, restart and read-only stability
# ---------------------------------------------------------------------------


def test_idempotent_build_queries_and_restart_stability(env):
    room = env.new_room()
    env.set_time(T0)
    news = _news()
    svc = NewsEvidenceService(event_store=SqliteEventStore())
    card, v1 = _mk_card(news, actor="user:informant", text="stable intel")
    _deliver(news, v1, "user:b")

    # Same owner + same business identity -> same pack; nothing text-deduplicated by content.
    first = svc.build_pack("user:b", items=[{"variant_id": v1, "label": "A"}], purpose="DISPUTE", title="one")
    again = svc.build_pack("user:b", items=[{"variant_id": v1, "label": "A"}], purpose="DISPUTE", title="one")
    assert first["ok"] and again["ok"] and again["idempotent"] is True
    assert first["pack"]["pack_id"] == again["pack"]["pack_id"] == again["pack"]["pack_id"]
    assert first["pack"]["pack_digest"] == again["pack"]["pack_digest"]
    # Same request_key, different content -> conflict.
    keyed = svc.build_pack("user:b", items=[{"variant_id": v1}], purpose="DISPUTE", request_key="pack-key")
    conflict = svc.build_pack("user:b", items=[{"variant_id": v1}, {"variant_id": v1}], purpose="DISPUTE", request_key="pack-key")
    assert keyed["ok"] and conflict["status"] == "CONFLICT"
    replay = svc.build_pack("user:b", items=[{"variant_id": v1}], purpose="DISPUTE", request_key="pack-key")
    assert replay["idempotent"] is True and replay["pack"]["pack_id"] == keyed["pack"]["pack_id"]
    # Different owner gets a distinct pack for the same referenced version (no shared pack).
    other = svc.build_pack("user:newowner", items=[{"variant_id": v1}], purpose="DISPUTE")
    assert other["status"] == "UNAUTHORIZED"  # not a holder; no pack created

    pid = first["pack"]["pack_id"]
    events_before = _count("events")
    ledger_before = _count("ledger_entries")
    packs_before = _count("news_evidence_packs")
    # Read-only reference/trace/search do not write events, ledger or packs.
    svc.reference_variant("user:b", variant_id=v1)
    trace_before = svc.trace_pack(pid, "user:b")
    svc.get_pack(pid, "user:b")
    svc.list_my_evidence("user:b", case_id=None)
    svc.search_holdings("user:b")
    trace_after = svc.trace_pack(pid, "user:b")
    assert trace_before["items"][0]["content_digest"] == trace_after["items"][0]["content_digest"]
    assert _count("events") == events_before
    assert _count("ledger_entries") == ledger_before
    assert _count("news_evidence_packs") == packs_before

    # Close the room connection and reopen with brand-new service objects (restart / reconnect).
    close_connection(room)
    env.set_time(T0)
    news2 = _news()
    svc2 = NewsEvidenceService(event_store=SqliteEventStore())
    reopened = svc2.get_pack(pid, "user:b")
    assert reopened["ok"] is True and reopened["view"] == "OWNER"
    assert reopened["pack"]["pack_digest"] == first["pack"]["pack_digest"]
    assert [i["item_id"] for i in reopened["items"]] == [i["item_id"] for i in first["items"]]
    assert reopened["items"][0]["snapshot"]["text"] == "stable intel"
    trace_reopened = svc2.trace_pack(pid, "user:b")
    assert trace_reopened["items"][0]["source_check"]["digest_match"] is True
    assert svc2.reference_variant("user:b", variant_id=v1)["ok"] is True
    assert svc2.reference_variant("user:mallory", variant_id=v1)["status"] == "UNAUTHORIZED"
    # Two packs exist (the auto-idempotent one and the explicitly keyed replay): both persist.
    assert svc2.list_my_evidence("user:b")["total_items"] == 2
    assert {p["pack_id"] for p in svc2.list_my_evidence("user:b")["packs"]} == {pid, keyed["pack"]["pack_id"]}
    assert svc2.search_holdings("user:b")["count"] >= 1
    # Idempotent build still resolves to the persisted pack after restart.
    after_restart = svc2.build_pack("user:b", items=[{"variant_id": v1, "label": "A"}], purpose="DISPUTE", title="one")
    assert after_restart["idempotent"] is True and after_restart["pack"]["pack_id"] == pid


# ---------------------------------------------------------------------------
# 8. Missing/unavailable/insufficient and explicit statuses
# ---------------------------------------------------------------------------


def test_unavailable_sources_missing_versions_and_insufficient_evidence(env):
    env.new_room()
    env.set_time(T0)
    news = _news()
    svc = NewsEvidenceService(event_store=SqliteEventStore())

    # Empty pack / only-unauthorised items -> explicit insufficient/denied, nothing persisted.
    assert svc.build_pack("user:b", items=[])["status"] == "INSUFFICIENT_EVIDENCE"
    packs_before = _count("news_evidence_packs")
    card1, v1 = _mk_card(news, actor="user:informant", text="not yours")
    _deliver(news, v1, "user:b")
    denied = svc.build_pack("user:mallory", items=[{"variant_id": v1}], purpose="DISPUTE")
    assert denied["ok"] is False and denied["status"] == "UNAUTHORIZED"
    assert "not yours" not in _texts(denied) and card1 not in _texts(denied)
    assert _count("news_evidence_packs") == packs_before
    assert svc.get_pack(str(uuid4()), "user:b")["status"] == "UNAUTHORIZED"
    assert svc.trace_pack(str(uuid4()), "user:b")["status"] == "UNAUTHORIZED"

    # A holder's missing version is VERSION_NOT_FOUND; a stranger gets UNAUTHORIZED.
    card2, v2 = _mk_card(news, actor="user:b", text="owned version")
    _deliver(news, v2, "user:b", frm="user:b")
    news.grant_ownership(card_id=card2, to_user_id="user:b", granter_id="user:b", now=T0)
    missing = str(uuid4())
    assert svc.reference_variant("user:b", variant_id=missing, card_id=card2)["status"] == "VERSION_NOT_FOUND"
    assert svc.reference_variant("user:mallory", variant_id=missing, card_id=card2)["status"] == "UNAUTHORIZED"
    build_missing = svc.build_pack("user:b", items=[{"variant_id": missing, "card_id": card2}], purpose="DISPUTE")
    assert build_missing["status"] == "VERSION_NOT_FOUND"

    # Snapshot survives deletion of the original variant: trace reports VERSION_NOT_FOUND but
    # get_pack still returns the exact historical version (evidence integrity after purge).
    pack_v = svc.build_pack("user:b", items=[{"variant_id": v2}], purpose="DISPUTE", title="variant purge")
    assert pack_v["ok"] is True
    pid_v = pack_v["pack"]["pack_id"]
    with get_connection() as conn:
        conn.execute("DELETE FROM news WHERE variant_id = ?", (v2,))
        conn.execute("DELETE FROM news_deliveries WHERE variant_id = ?", (v2,))
    assert svc.reference_variant("user:b", variant_id=v2)["status"] == "UNAUTHORIZED"
    trace_v = svc.trace_pack(pid_v, "user:b")
    assert trace_v["items"][0]["source_check"]["source_status"] == "VERSION_NOT_FOUND"
    assert trace_v["items"][0]["source_check"]["digest_match"] is None
    assert trace_v["items"][0]["snapshot"]["text"] == "owned version"
    assert trace_v["source_status"]["unavailable_item_ids"] == [trace_v["items"][0]["item_id"]]
    assert svc.get_pack(pid_v, "user:b")["items"][0]["snapshot"]["text"] == "owned version"

    # Deleting the card wrapper (main row) makes the original material UNAVAILABLE to a holder.
    card3, v3 = _mk_card(news, actor="user:b", text="wrapper purge")
    _deliver(news, v3, "user:b", frm="user:b")
    news.grant_ownership(card_id=card3, to_user_id="user:b", granter_id="user:b", now=T0)
    pack_w = svc.build_pack("user:b", items=[{"variant_id": v3}], purpose="DISPUTE", title="wrapper purge")
    assert pack_w["ok"] is True
    with get_connection() as conn:
        conn.execute("DELETE FROM news WHERE card_id = ? AND variant_id IS NULL", (card3,))
    trace_w = svc.trace_pack(pack_w["pack"]["pack_id"], "user:b")
    assert trace_w["items"][0]["source_check"]["source_status"] == "UNAVAILABLE"
    assert trace_w["items"][0]["snapshot"]["text"] == "wrapper purge"
    # Public observer still cannot probe a private/now-unavailable version.
    assert svc.reference_variant("public", variant_id=v3, card_id=card3)["status"] == "UNAUTHORIZED"
