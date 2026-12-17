"""Read-only world boundaries: default-world init, legacy rooms and as_of.

Regression coverage for design 23 §1B ("构造只读服务时写入世界") and §2:

* constructing default credit-history / news-evidence services and reading from
  them must never register the default agency, create accounts/events/ledger
  entries/tables/indexes or call an adapter;
* a legacy room missing the attestation / news-evidence tables returns an
  explicit, non-leaking ``not_initialized``/``UNAVAILABLE`` state without DDL,
  and only an explicit migration makes it readable;
* a default world initialised at a later instant is never shown as existing
  (registration, cases, statements, events) at an earlier ``as_of`` cutoff;
* public / unauthorised views do not leak objects or existence.

All tests use isolated room SQLite databases and deterministic explicit clocks;
no network, model, or production data directory is touched.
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

from attestation_fixture import T0, env  # noqa: E402
from credit_history_fixture import open_exception_case  # noqa: E402

from ifrontier.infra.sqlite import attestations as attestation_store  # noqa: E402
from ifrontier.infra.sqlite import news_evidence as evidence_db  # noqa: E402
from ifrontier.infra.sqlite.db import (  # noqa: E402
    close_connection,
    get_connection,
    room_id_var,
)
from ifrontier.infra.sqlite.event_store import SqliteEventStore, init_event_store_schema  # noqa: E402
from ifrontier.services import news_evidence_records as evidence_records  # noqa: E402
from ifrontier.services import attestation_reference  # noqa: E402
from ifrontier.services.attestation_registry import AttestationNotFoundError  # noqa: E402
from ifrontier.services.attestation_services import AttestationService  # noqa: E402
from ifrontier.services.attestation_world import (  # noqa: E402
    ATTESTATION_TABLES,
    NEWS_EVIDENCE_TABLES,
    ensure_room_attestation_world,
    ensure_room_information_schema,
)
from ifrontier.services.credit_history import (  # noqa: E402
    CreditHistoryNotFoundError,
    CreditHistoryService,
    build_credit_history,
    get_guarantee_disclosure,
)
from ifrontier.services.news import NewsService  # noqa: E402
from ifrontier.services.news_evidence import (  # noqa: E402
    NewsEvidenceService,
    STATUS_OK,
    STATUS_UNAUTHORIZED,
    STATUS_UNAVAILABLE,
)
from ifrontier.services.news_evidence_sources import EvidenceError  # noqa: E402

# Deterministic economic instants (all explicit; no wall clock).
T_BEFORE = "2026-12-17T09:00:00+00:00"
T_INIT = "2026-12-17T12:00:00+00:00"
T_AGENCY = "2026-12-17T12:20:00+00:00"
T_CASE = "2026-12-17T12:30:00+00:00"
T_ISSUE = "2026-12-17T13:00:00+00:00"
T_DISCLOSE = "2026-12-17T13:10:00+00:00"
T_AFTER = "2026-12-17T14:00:00+00:00"

KEY_TABLE_NAMES = (
    "attestation_services",
    "attestation_cases",
    "attestation_claims",
    "attestation_adapter_calls",
    "news_evidence_packs",
    "news_evidence_items",
    "news_evidence_declarations",
    "accounts",
    "ledger_entries",
    "events",
    "news",
    "news_deliveries",
)

MINIMAL_BASE_SQL = """
CREATE TABLE IF NOT EXISTS accounts (
    account_id TEXT PRIMARY KEY,
    owner_type TEXT NOT NULL,
    caste_id TEXT,
    cash REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    total_valuation REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS positions (
    account_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    quantity REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (account_id, symbol),
    FOREIGN KEY (account_id) REFERENCES accounts(account_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS ledger_entries (
    entry_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    asset_type TEXT NOT NULL,
    symbol TEXT NOT NULL,
    delta REAL NOT NULL,
    event_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (account_id) REFERENCES accounts(account_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS game_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


# ---------------------------------------------------------------------------
# Snapshot / setup helpers
# ---------------------------------------------------------------------------


def _master_snapshot() -> dict[tuple[str, str], str | None]:
    """sqlite_master tables/indexes/triggers/views and their SQL (no DDL)."""
    rows = get_connection().execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master "
        "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
    ).fetchall()
    return {(str(r["type"]), str(r["name"])): r["sql"] for r in rows}


def _count_table(name: str) -> int | None:
    conn = get_connection()
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    if exists is None:
        return None
    return int(conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0])


def _db_snapshot(tables: tuple[str, ...] = KEY_TABLE_NAMES) -> dict[str, int | None]:
    return {name: _count_table(name) for name in tables}


def _blob(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _new_minimal_room(env, *, name: str = "minimal") -> str:
    """Room with only the minimal base tables (accounts/positions/ledger/events)."""
    rid = f"{name}-{uuid4().hex[:10]}"
    room_id_var.set(rid)
    env.rooms.append(rid)
    conn = get_connection()
    conn.executescript(MINIMAL_BASE_SQL)
    conn.commit()
    init_event_store_schema()
    return rid


def _mk_news_card(news: NewsService, *, actor: str, text: str, at: str = T0):
    card_id, _event = news.create_card(
        kind="LEAK",
        image_anchor_id=None,
        image_uri=None,
        truth_payload={"note": "readonly boundary test"},
        symbols=["AAA"],
        tags=["test"],
        actor_id=actor,
        now=at,
    )
    variant_id, _v = news.emit_variant(
        card_id=card_id, author_id=actor, text=text, parent_variant_id=None, now=at
    )
    return card_id, variant_id


def _deliver(news: NewsService, variant_id: str, to_player: str, *, at: str = T0, reason: str = "PRIVATE_BRIEF"):
    delivery_id, _event = news.deliver_variant(
        variant_id=variant_id,
        to_player_id=to_player,
        from_actor_id="user:informant",
        visibility_level="NORMAL",
        delivery_reason=reason,
        now=at,
    )
    return delivery_id


def _assert_not_initialized_credit(result: dict, *, expect_missing: bool = True) -> None:
    init = result["initialization"]
    assert init["status"] == "not_initialized"
    assert init["schema_ready"] is False
    assert init["world_initialized"] is False
    assert init["default_agency"]["issuer"] == "unverified"
    assert init["default_agency"]["reviewer"] == "unverified"
    assert init["at_as_of"]["status"] == "not_initialized"
    assert init["at_as_of"]["world_initialized"] is False
    if expect_missing:
        assert init["missing_tables"]
        assert set(result["coverage"]["sources_not_initialized"]) == set(init["missing_tables"])
    assert result["records"] == []
    assert any("not initialized" in caveat.lower() for caveat in result["caveats"])


def _assert_not_initialized_evidence(result: dict, *, schema: str = "news_evidence") -> None:
    assert result["ok"] is False
    assert result["status"] == STATUS_UNAVAILABLE
    assert result["reason"] == f"{schema}_schema_not_initialized"
    init = result["initialization"]
    assert init["status"] == "not_initialized"
    assert init["schema"] == schema
    assert init["missing_tables"]
    assert "not initialized" in init["note"].lower()


# ---------------------------------------------------------------------------
# 1. Empty base schema / blank room: construction + reads create nothing
# ---------------------------------------------------------------------------


def test_default_reads_on_empty_base_schema_create_nothing(env):
    room = _new_minimal_room(env, name="blank-readonly")
    env.set_time(T0)
    master_before = _master_snapshot()
    counts_before = _db_snapshot()
    assert counts_before["attestation_services"] is None
    assert counts_before["attestation_adapter_calls"] is None
    assert counts_before["news_evidence_packs"] is None
    assert counts_before["accounts"] == 0
    assert counts_before["ledger_entries"] == 0
    assert counts_before["events"] == 0
    assert not any(("table", table) in master_before for table in ATTESTATION_TABLES)
    assert not any(("table", table) in master_before for table in NEWS_EVIDENCE_TABLES)

    # --- default credit-history service, first and repeated queries -----
    credit = CreditHistoryService()
    uninit_claims: list[dict] = []
    for observer in ("public", "user:alice", None):
        for subject in ("user:alice", "registry:default", "company:AAA"):
            res = credit.get_credit_history(observer, subject, as_of=T0, limit=500)
            _assert_not_initialized_credit(res)
            assert "user:alice" in _blob(res["subject"]) or subject in _blob(res["subject"])
            uninit_claims.append(res)
    # Public and self views on an uninitialised room are equally empty; no
    # object identifiers or display names are fabricated.
    public_res = credit.get_credit_history("public", "user:alice", as_of=T0)
    self_res = credit.get_credit_history("user:alice", "user:alice", as_of=T0)
    internal_res = credit.get_credit_history(None, "user:alice", as_of=T0)
    assert public_res["view"]["scope"] == "PUBLIC"
    assert self_res["view"]["scope"] == "OBSERVER_ENTITLED"
    assert internal_res["view"]["scope"] == "INTERNAL"
    assert public_res["records"] == self_res["records"] == internal_res["records"] == []
    for res in (public_res, self_res, internal_res):
        assert "登记局驻场核验官" not in _blob(res)
        assert "独立复核席" not in _blob(res)

    # Convenience functions use the same read-only default service.
    for res in (
        build_credit_history("public", "user:alice", as_of=T0),
        build_credit_history("user:alice", "user:alice", as_of=T0),
    ):
        _assert_not_initialized_credit(res)

    # Guarantee disclosure layers are empty and explicitly uninitialised.
    g_pub = get_guarantee_disclosure("public", "user:alice", as_of=T0)
    g_self = get_guarantee_disclosure("user:alice", "user:alice", as_of=T0)
    g_internal = get_guarantee_disclosure(None, "user:alice", as_of=T0)
    for res in (g_pub, g_self, g_internal):
        init = res["initialization"]
        assert init["status"] == "not_initialized"
        assert init["schema_ready"] is False
        assert init["at_as_of"]["status"] == "not_initialized"
        assert res["guarantees"]["layers"]["registered"]["items"] == []
        assert res["guarantees"]["layers"]["public_disclosure"]["items"] == []
        assert res["guarantees"]["total_exposure"]["status"] == "unknown"
        assert any("not initialized" in caveat.lower() for caveat in res["caveats"])
    assert g_pub["selection"]["mode"] == "PUBLIC_ONLY"
    assert g_self["selection"]["mode"] == "ALL_READABLE_FOR_SUBJECT"
    # Explicit case_ids on an uninitialised room keeps the existing generic
    # denial (no existence probe, no implicit schema creation).
    with pytest.raises(CreditHistoryNotFoundError):
        credit.get_guarantee_disclosure("user:alice", "user:alice", case_ids=[str(uuid4())], as_of=T0)

    # --- default news-evidence service reads ----------------------------
    evidence = NewsEvidenceService(event_store=SqliteEventStore())
    missing_id = str(uuid4())
    _assert_not_initialized_evidence(evidence.get_pack(missing_id, "user:alice"))
    _assert_not_initialized_evidence(evidence.trace_pack(missing_id, "user:alice"))
    _assert_not_initialized_evidence(evidence.list_my_evidence("user:alice"))
    _assert_not_initialized_evidence(evidence.reference_claim("user:alice", claim_id=missing_id), schema="attestation")
    _assert_not_initialized_evidence(
        evidence.reference_declaration("user:alice", declaration_id=missing_id)
    )
    # Source-only readings use raw SELECTs: no evidence tables, no writes.
    assert evidence.reference_variant("user:alice", variant_id=missing_id)["status"] == STATUS_UNAVAILABLE
    receipt_res = evidence.reference_receipt("user:alice", event_id=missing_id)
    assert receipt_res["ok"] is False and receipt_res["status"] in {STATUS_UNAUTHORIZED, STATUS_UNAVAILABLE}
    chat_res = evidence.reference_chat_message("user:alice", message_id=missing_id)
    assert chat_res["ok"] is False and chat_res["status"] in {STATUS_UNAUTHORIZED, STATUS_UNAVAILABLE}
    holdings_res = evidence.search_holdings("user:alice")
    assert holdings_res["ok"] is False and holdings_res["status"] == STATUS_UNAVAILABLE
    with pytest.raises(EvidenceError) as excinfo:
        evidence_records.resolve_claim("user:alice", claim_id=missing_id)
    assert excinfo.value.status == STATUS_UNAVAILABLE
    assert "not_initialized" in excinfo.value.reason

    # Nothing was created and no business row changed.
    assert _db_snapshot() == counts_before
    assert _master_snapshot() == master_before
    assert counts_before["accounts"] == 0 and counts_before["events"] == 0
    assert counts_before["attestation_adapter_calls"] is None

    # Repeat construction/queries on the same connection (idempotent reads).
    assert CreditHistoryService().get_credit_history("public", "user:alice", as_of=T0)["initialization"]["status"] == "not_initialized"
    assert NewsEvidenceService().list_my_evidence("user:alice")["status"] == STATUS_UNAVAILABLE
    assert _db_snapshot() == counts_before
    assert _master_snapshot() == master_before

    # Reconnect / fresh connection after "restart": same stable read results.
    close_connection(room)
    room_id_var.set(room)
    restarted_credit = CreditHistoryService().get_credit_history("public", "user:alice", as_of=T0)
    _assert_not_initialized_credit(restarted_credit)
    assert restarted_credit == public_res
    restarted_evidence = NewsEvidenceService(event_store=SqliteEventStore())
    _assert_not_initialized_evidence(restarted_evidence.list_my_evidence("user:alice"))
    with pytest.raises(EvidenceError) as excinfo2:
        evidence_records.resolve_claim("user:alice", claim_id=missing_id)
    assert excinfo2.value.status == STATUS_UNAVAILABLE
    assert _db_snapshot() == counts_before
    assert _master_snapshot() == master_before


def test_reads_with_schema_but_no_default_world_do_not_register_agency(env):
    room = _new_minimal_room(env, name="schema-no-world")
    env.set_time(T0)
    # Explicit schema migration only: tables exist, but no default world.
    attestation_store.init_attestation_schema()
    evidence_db.init_news_evidence_schema()
    master_before = _master_snapshot()
    counts_before = _db_snapshot()
    assert counts_before["attestation_services"] == 0
    assert counts_before["attestation_adapter_calls"] == 0
    assert counts_before["accounts"] == 0
    assert counts_before["ledger_entries"] == 0
    assert counts_before["events"] == 0

    credit = CreditHistoryService()
    results = [
        credit.get_credit_history(observer, subject, as_of=T0, limit=500)
        for observer, subject in (
            ("public", "user:alice"),
            ("user:alice", "user:alice"),
            (None, "user:alice"),
            ("public", "registry:default"),
        )
    ]
    for res in results:
        init = res["initialization"]
        assert init["status"] == "schema_ready"
        assert init["schema_ready"] is True
        assert init["world_initialized"] is False
        assert init["missing_tables"] == []
        assert init["default_agency"]["issuer"] == "absent"
        assert init["default_agency"]["reviewer"] == "absent"
        assert init["at_as_of"]["status"] == "schema_ready"
        assert init["at_as_of"]["world_initialized"] is False
        assert res["coverage"]["sources_not_initialized"] == []
        assert res["records"] == []
    # No automatic agency registration, accounts or events.
    assert _db_snapshot() == counts_before
    assert _master_snapshot() == master_before

    for res in (
        get_guarantee_disclosure("public", "user:alice", as_of=T0),
        get_guarantee_disclosure("user:alice", "user:alice", as_of=T0),
    ):
        assert res["initialization"]["status"] == "schema_ready"
        assert res["initialization"]["world_initialized"] is False
        assert res["guarantees"]["layers"]["registered"]["items"] == []

    # News evidence: schema exists, default world does not.  Reads stay
    # generic/empty and never create the default agency.
    evidence = NewsEvidenceService(event_store=SqliteEventStore())
    missing_id = str(uuid4())
    pack_res = evidence.get_pack(missing_id, "user:alice")
    assert pack_res["ok"] is False and pack_res["status"] == STATUS_UNAUTHORIZED
    assert "initialization" not in pack_res
    trace_res = evidence.trace_pack(missing_id, "user:alice")
    assert trace_res["ok"] is False and trace_res["status"] == STATUS_UNAUTHORIZED
    listed = evidence.list_my_evidence("user:alice")
    assert listed["ok"] is True and listed["packs"] == [] and listed["items"] == []
    claim_res = evidence.reference_claim("user:alice", claim_id=missing_id)
    assert claim_res["ok"] is False and claim_res["status"] == STATUS_UNAUTHORIZED
    assert "initialization" not in claim_res
    with pytest.raises(EvidenceError) as excinfo:
        evidence_records.resolve_claim("user:alice", claim_id=missing_id)
    assert excinfo.value.status == STATUS_UNAUTHORIZED

    assert _db_snapshot() == counts_before
    assert _master_snapshot() == master_before

    # Only an explicit world initialisation registers the default agencies.
    init_result = ensure_room_attestation_world(now=T_INIT)
    assert init_result["status"] == "initialized"
    assert init_result["idempotent"] is False
    after = _db_snapshot()
    assert after["attestation_services"] == 2
    assert after["accounts"] == 4
    assert after["events"] == 2
    assert after["ledger_entries"] == 0
    assert after["attestation_adapter_calls"] == 0
    assert after["news_evidence_packs"] == 0
    master_after_init = _master_snapshot()

    # Reads now report initialized at/after T_INIT, still write nothing.
    after_res = credit.get_credit_history("public", "registry:default", as_of=T_INIT, limit=500)
    assert after_res["initialization"]["status"] == "initialized"
    assert after_res["initialization"]["world_initialized"] is True
    assert after_res["initialization"]["at_as_of"]["status"] == "initialized"
    assert after_res["subject"]["display_name"] == "登记局驻场核验官"
    assert after_res["guarantees"]["declared_liability_limit"][0]["service_id"] == "registry:default"
    assert _db_snapshot() == after
    assert _master_snapshot() == master_after_init


def test_reads_on_tables_without_additive_indexes_do_not_create_indexes(env):
    """Old room with all tables but missing additive indexes: reads stay DDL-free.

    The storage layer keeps its full-scan fallback; only an explicit
    ``init_*_schema()`` migration restores the indexes.
    """
    room = _new_minimal_room(env, name="missing-indexes")
    env.set_time(T0)
    attestation_store.init_attestation_schema()
    evidence_db.init_news_evidence_schema()
    conn = get_connection()
    existing = {
        str(row["name"])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index'"
        ).fetchall()
    }
    candidates = (
        "idx_attestation_cases_open",
        "idx_events_event_type",
        "idx_events_news_variant_id",
        "idx_events_news_card_id",
    )
    dropped = [name for name in candidates if name in existing]
    assert dropped, "expected additive indexes from explicit migration"
    for name in dropped:
        conn.execute(f'DROP INDEX IF EXISTS "{name}"')
    conn.commit()
    master_before = _master_snapshot()
    counts_before = _db_snapshot()
    for name in dropped:
        assert ("index", name) not in master_before

    credit = CreditHistoryService()
    result = credit.get_credit_history("public", "user:alice", as_of=T0, limit=500)
    assert result["initialization"]["status"] == "schema_ready"
    assert result["records"] == []
    guarantee = get_guarantee_disclosure("public", "user:alice", as_of=T0)
    assert guarantee["initialization"]["status"] == "schema_ready"
    assert guarantee["guarantees"]["layers"]["registered"]["items"] == []

    evidence = NewsEvidenceService(event_store=SqliteEventStore())
    missing_id = str(uuid4())
    listed = evidence.list_my_evidence("user:alice")
    assert listed["ok"] is True and listed["packs"] == [] and listed["items"] == []
    assert evidence.get_pack(missing_id, "user:alice")["status"] == STATUS_UNAUTHORIZED
    assert evidence.reference_variant("user:alice", variant_id=missing_id)["status"] == STATUS_UNAVAILABLE
    assert evidence.search_holdings("user:alice")["ok"] is False

    # Direct read methods on an unregistered world use the read-only store
    # path: generic/empty results, never schema or index DDL.
    svc = AttestationService(ensure_defaults=False)
    assert svc.list_services() == []
    assert svc.list_cases("public") == []
    assert svc.list_quotes(observer_id="user:alice") == []
    assert svc.list_adapter_calls() == []
    assert svc.adapter_call_count() == 0
    for call in (
        lambda: svc.get_service("registry:default"),
        lambda: svc.get_case("public", missing_id),
        lambda: svc.get_claim("public", missing_id),
        lambda: svc.list_claims("public", missing_id),
        lambda: svc.list_payments(observer_id="user:alice", case_id=missing_id),
        lambda: svc.get_quote(observer_id="user:alice", quote_id=missing_id),
        lambda: svc.get_material("public", missing_id),
        lambda: svc.list_materials("public", missing_id),
        lambda: svc.get_challenge("public", missing_id),
        lambda: svc.list_challenges("public", missing_id),
        lambda: attestation_reference.candidate_binding(missing_id),
        lambda: attestation_reference.binding_candidates(missing_id),
    ):
        with pytest.raises(AttestationNotFoundError):
            call()
    denied_binding = attestation_reference.resolve_binding(
        {"case_id": missing_id, "protocol_version": "attest-v1", "claim_id": missing_id},
        observer_id="public",
    )
    assert denied_binding["readable"] is False
    assert denied_binding["status"] in {"NOT_ACCESSIBLE", "NOT_FOUND"}
    assert attestation_reference.resolve_contract_reference("public", missing_id)["status"] == "NOT_ACCESSIBLE"

    assert _db_snapshot() == counts_before
    assert _master_snapshot() == master_before
    for name in dropped:
        assert ("index", name) not in _master_snapshot()

    # Explicit migration repairs the indexes; subsequent reads remain write-free.
    attestation_store.init_attestation_schema()
    evidence_db.init_news_evidence_schema()
    master_migrated = _master_snapshot()
    for name in dropped:
        assert ("index", name) in master_migrated
    assert credit.get_credit_history("public", "user:alice", as_of=T0)["records"] == []
    assert evidence.list_my_evidence("user:alice")["ok"] is True
    assert _master_snapshot() == master_migrated


# ---------------------------------------------------------------------------
# 2. Legacy room without attestation / news-evidence tables
# ---------------------------------------------------------------------------


def _legacy_room(env, *, name: str = "legacy"):
    room = env.new_room(name=name, seed=False)
    conn = get_connection()
    for table in ATTESTATION_TABLES + NEWS_EVIDENCE_TABLES:
        conn.execute(f'DROP TABLE IF EXISTS "{table}"')
    conn.commit()
    close_connection(room)
    room_id_var.set(room)
    env.set_time(T0)
    env.fund("user:alice", 5_000.0)
    news = NewsService(SqliteEventStore())
    card_id, variant_id = _mk_news_card(news, actor="user:informant", text="legacy-rumor-secret")
    delivery_id = _deliver(news, variant_id, "user:alice")
    return {
        "room": room,
        "card_id": card_id,
        "variant_id": variant_id,
        "delivery_id": delivery_id,
    }


def test_legacy_room_reads_do_not_create_schema_and_migrate_explicitly(env):
    legacy = _legacy_room(env)
    room = legacy["room"]
    master_before = _master_snapshot()
    counts_before = _db_snapshot()
    assert counts_before["attestation_services"] is None
    assert counts_before["news_evidence_packs"] is None
    assert counts_before["accounts"] >= 2  # seeded base accounts + user:alice
    assert counts_before["news"] >= 2  # seeded/genesis rows + card wrapper + variant
    assert counts_before["news_deliveries"] == 1

    # --- read-only refusal before migration --------------------------------
    credit = CreditHistoryService()
    for observer in ("public", "user:alice", "user:mallory", None):
        for subject in ("user:alice", "registry:default"):
            res = credit.get_credit_history(observer, subject, as_of=T0, limit=500)
            _assert_not_initialized_credit(res)
            blob = _blob(res)
            assert legacy["card_id"] not in blob and legacy["variant_id"] not in blob
            assert "legacy-rumor-secret" not in blob and "user:informant" not in blob
    for res in (
        get_guarantee_disclosure("public", "user:alice", as_of=T0),
        get_guarantee_disclosure("user:alice", "user:alice", as_of=T0),
        get_guarantee_disclosure(None, "user:alice", as_of=T0),
    ):
        assert res["initialization"]["status"] == "not_initialized"
        assert res["guarantees"]["layers"]["registered"]["items"] == []
        assert "legacy-rumor-secret" not in _blob(res)
    with pytest.raises(CreditHistoryNotFoundError):
        credit.get_guarantee_disclosure("user:alice", "user:alice", case_ids=[legacy["variant_id"]], as_of=T0)

    evidence = NewsEvidenceService(event_store=SqliteEventStore())
    missing_id = str(uuid4())
    _assert_not_initialized_evidence(evidence.get_pack(legacy["card_id"], "user:alice"))
    _assert_not_initialized_evidence(evidence.trace_pack(legacy["card_id"], "user:alice"))
    _assert_not_initialized_evidence(evidence.list_my_evidence("user:alice"))
    _assert_not_initialized_evidence(evidence.reference_claim("user:alice", claim_id=missing_id), schema="attestation")
    _assert_not_initialized_evidence(
        evidence.reference_declaration("user:alice", declaration_id=missing_id)
    )
    with pytest.raises(EvidenceError) as excinfo:
        evidence_records.resolve_claim("user:alice", claim_id=missing_id)
    assert excinfo.value.status == STATUS_UNAVAILABLE
    assert "not_initialized" in excinfo.value.reason

    # The existing news source itself is still readable (source resolution is
    # not gated on the evidence/attestation schema) and leaks nothing to others.
    allowed = evidence.reference_variant("user:alice", variant_id=legacy["variant_id"])
    assert allowed["ok"] is True and allowed["status"] == STATUS_OK
    assert allowed["item"]["snapshot"]["text"] == "legacy-rumor-secret"
    denied = evidence.reference_variant("user:mallory", variant_id=legacy["variant_id"])
    assert denied["ok"] is False and denied["status"] == STATUS_UNAUTHORIZED
    assert "legacy-rumor-secret" not in _blob(denied)
    missing_variant = evidence.reference_variant("user:alice", variant_id=missing_id)
    assert missing_variant["ok"] is False and missing_variant["status"] in {STATUS_UNAUTHORIZED, "VERSION_NOT_FOUND"}
    holdings = evidence.search_holdings("user:alice")
    assert holdings["ok"] is True and holdings["count"] >= 1
    assert "legacy-rumor-secret" in _blob(holdings)

    # No implicit DDL from any of the read paths.
    assert _db_snapshot() == counts_before
    assert _master_snapshot() == master_before

    # --- explicit migration step 1: attestation schema only ----------------
    attestation_store.init_attestation_schema()
    counts_step1 = _db_snapshot()
    assert counts_step1["attestation_services"] == 0
    assert counts_step1["news_evidence_packs"] is None
    assert counts_step1["accounts"] == counts_before["accounts"]
    assert counts_step1["events"] == counts_before["events"]

    step1 = credit.get_credit_history("public", "user:alice", as_of=T0, limit=500)
    assert step1["initialization"]["status"] == "schema_ready"
    assert step1["initialization"]["schema_ready"] is True
    assert step1["initialization"]["world_initialized"] is False
    assert step1["records"] == []
    assert "legacy-rumor-secret" not in _blob(step1)
    # News evidence is still uninitialised even though attestation tables exist.
    _assert_not_initialized_evidence(evidence.list_my_evidence("user:alice"))
    claim_without_world = evidence.reference_claim("user:alice", claim_id=missing_id)
    assert claim_without_world["ok"] is False and claim_without_world["status"] == STATUS_UNAUTHORIZED
    # Attestation tables exist but hold no default agency: a read must not
    # create one (generic denial for missing claims, not a world write).
    assert _db_snapshot() == counts_step1

    # --- explicit migration step 2: news-evidence schema -------------------
    evidence_db.init_news_evidence_schema()
    counts_step2 = _db_snapshot()
    assert counts_step2["news_evidence_packs"] == 0
    assert counts_step2["attestation_services"] == 0
    assert counts_step2["accounts"] == counts_before["accounts"]
    assert counts_step2["events"] == counts_before["events"]
    assert evidence.get_pack(legacy["card_id"], "user:alice")["status"] == STATUS_UNAUTHORIZED
    assert evidence.list_my_evidence("user:alice")["ok"] is True
    assert evidence.reference_declaration("user:alice", declaration_id=missing_id)["status"] == STATUS_UNAUTHORIZED
    with pytest.raises(EvidenceError) as excinfo_step2:
        evidence_records.resolve_claim("user:alice", claim_id=missing_id)
    assert excinfo_step2.value.status == STATUS_UNAUTHORIZED
    master_step2 = _master_snapshot()

    # --- explicit world initialization (room/economic clock) ---------------
    init_result = ensure_room_attestation_world(now=T_INIT)
    assert init_result["now"] == T_INIT and init_result["status"] == "initialized"
    counts_world = _db_snapshot()
    assert counts_world["attestation_services"] == 2
    assert counts_world["accounts"] == counts_before["accounts"] + 4
    assert counts_world["events"] == counts_before["events"] + 2
    assert counts_world["ledger_entries"] == counts_before["ledger_entries"]
    assert counts_world["attestation_adapter_calls"] == 0
    for account in ("registry:default:bond", "registry:default:operating", "registry:review:bond", "registry:review:operating"):
        row = get_connection().execute("SELECT cash FROM accounts WHERE account_id = ?", (account,)).fetchone()
        assert row is not None and float(row["cash"]) == 0.0

    world_view = credit.get_credit_history("public", "user:alice", as_of=T_INIT, limit=500)
    assert world_view["initialization"]["status"] == "initialized"
    assert world_view["initialization"]["at_as_of"]["status"] == "initialized"
    assert _db_snapshot() == counts_world
    # World initialisation writes rows, not additional schema objects beyond
    # the explicitly migrated tables/indexes.
    assert _master_snapshot() == master_step2

    # After migration, source reads keep working and reads stay write-free.
    assert evidence.reference_variant("user:alice", variant_id=legacy["variant_id"])["ok"] is True
    assert evidence.search_holdings("user:alice")["ok"] is True
    assert evidence.list_my_evidence("user:alice")["ok"] is True
    assert credit.get_credit_history("public", "registry:default", as_of=T_INIT, limit=500)["initialization"]["status"] == "initialized"
    assert _db_snapshot() == counts_world


def test_partial_legacy_schema_returns_not_initialized_instead_of_500(env):
    room = _new_minimal_room(env, name="partial-legacy")
    env.set_time(T0)
    attestation_store.init_attestation_schema()
    # Simulate a half-migrated room: one required attestation table is absent.
    get_connection().execute("DROP TABLE attestation_cases")
    get_connection().commit()
    close_connection(room)
    room_id_var.set(room)

    master_before = _master_snapshot()
    counts_before = _db_snapshot()
    assert counts_before["attestation_cases"] is None
    assert counts_before["attestation_services"] == 0

    credit = CreditHistoryService()
    public_res = credit.get_credit_history("public", "user:alice", as_of=T0)
    self_res = credit.get_credit_history("user:alice", "user:alice", as_of=T0)
    internal_res = credit.get_credit_history(None, "user:alice", as_of=T0)
    for res in (public_res, self_res, internal_res):
        _assert_not_initialized_credit(res)
        assert "attestation_cases" in res["initialization"]["missing_tables"]
        assert res["records"] == []
    g_res = credit.get_guarantee_disclosure("public", "user:alice", as_of=T0)
    assert g_res["initialization"]["status"] == "not_initialized"
    assert "attestation_cases" in g_res["initialization"]["missing_tables"]
    with pytest.raises(CreditHistoryNotFoundError):
        credit.get_guarantee_disclosure("user:alice", "user:alice", case_ids=[str(uuid4())], as_of=T0)

    evidence = NewsEvidenceService(event_store=SqliteEventStore())
    missing = str(uuid4())
    _assert_not_initialized_evidence(evidence.get_pack(missing, "user:alice"))
    _assert_not_initialized_evidence(evidence.reference_claim("user:alice", claim_id=missing), schema="attestation")
    _assert_not_initialized_evidence(
        evidence.reference_declaration("user:alice", declaration_id=missing)
    )
    with pytest.raises(EvidenceError) as excinfo:
        evidence_records.resolve_claim("user:alice", claim_id=missing)
    assert excinfo.value.status == STATUS_UNAVAILABLE and "not_initialized" in excinfo.value.reason

    assert _db_snapshot() == counts_before
    assert _master_snapshot() == master_before

    # Explicit migration repairs the missing table; reads become generic/empty.
    migrated = ensure_room_information_schema()
    assert migrated["attestation"]["schema_ready"] is True
    assert migrated["news_evidence"]["schema_ready"] is True
    repaired = credit.get_credit_history("public", "user:alice", as_of=T0)
    assert repaired["initialization"]["status"] == "schema_ready"
    assert repaired["initialization"]["missing_tables"] == []
    assert repaired["records"] == []
    assert evidence.list_my_evidence("user:alice")["ok"] is True
    assert evidence.get_pack(missing, "user:alice")["status"] == STATUS_UNAUTHORIZED


# ---------------------------------------------------------------------------
# 3. Historical visibility: late world initialisation is not back-dated
# ---------------------------------------------------------------------------


def test_default_world_initialized_later_is_invisible_at_earlier_as_of(env):
    room = env.new_room(name="history", seed=False)
    env.set_time(T_INIT)
    init_result = ensure_room_attestation_world()
    assert init_result["now"] == T_INIT
    assert init_result["time_basis"] == "economic_clock"
    row = get_connection().execute(
        "SELECT created_at FROM attestation_services WHERE service_id = 'registry:default'"
    ).fetchone()
    assert row is not None and row["created_at"] == T_INIT
    assert T_INIT != T_BEFORE

    svc = AttestationService(ensure_defaults=False)
    # An empty but already-initialised world at the init instant: no records,
    # but NOT "not_initialized" and NOT "before_world_initialization".
    empty_init = CreditHistoryService().get_credit_history(
        "user:subject", "user:subject", as_of=T_INIT, limit=500
    )
    assert empty_init["records"] == []
    assert empty_init["initialization"]["status"] == "initialized"
    assert empty_init["initialization"]["at_as_of"]["status"] == "initialized"
    assert empty_init["initialization"]["at_as_of"]["world_initialized"] is True
    assert empty_init["coverage"]["sources_not_initialized"] == []
    assert not any("not initialized" in c.lower() for c in empty_init["caveats"])
    assert not any("after this as_of" in c for c in empty_init["caveats"])

    # Business records created after the world initialisation.
    svc.register_service(
        operator_id="user:alice",
        service_id="alice-bureau",
        display_name="Alice 调查社",
        now=T_AGENCY,
    )
    case_id, claim_id, _ = open_exception_case(
        env,
        svc,
        request_key="hist-case",
        open_at=T_CASE,
        tick_at=T_ISSUE,
        signals=("violation",),
        request_overrides={"observation_start": T_CASE, "observation_end": T_ISSUE},
    )
    assert claim_id
    disclosed = svc.disclose_statement(claim_id=claim_id, actor_id="user:client", now=T_DISCLOSE)
    assert disclosed["visibility"] == "PUBLIC"
    adapter_calls_before = svc.adapter_call_count()
    assert adapter_calls_before >= 1
    counts_before = _db_snapshot()
    master_before = _master_snapshot()

    credit = CreditHistoryService()

    # --- as_of BEFORE the default world existed ---------------------------
    public_before = credit.get_credit_history("public", "user:subject", as_of=T_BEFORE, limit=500)
    self_before = credit.get_credit_history("user:subject", "user:subject", as_of=T_BEFORE, limit=500)
    internal_before = credit.get_credit_history(None, "user:subject", as_of=T_BEFORE, limit=500)
    for res, expected_scope in (
        (public_before, "PUBLIC"),
        (self_before, "OBSERVER_ENTITLED"),
        (internal_before, "INTERNAL"),
    ):
        assert res["view"]["scope"] == expected_scope
        assert res["records"] == []
        init = res["initialization"]
        assert init["status"] == "initialized"  # DB is initialised now...
        assert init["world_initialized"] is True
        assert init["at_as_of"]["status"] == "before_world_initialization"
        assert init["at_as_of"]["world_initialized"] is False
        assert init["at_as_of"]["issuer_registered_at_as_of"] is False
        assert init["at_as_of"]["reviewer_registered_at_as_of"] is False
        assert init["as_of"] == T_BEFORE and init["missing_tables"] == []
        assert res["coverage"]["visible_record_count"] == 0
        assert any("initialized after this as_of" in caveat for caveat in res["caveats"])
        blob = _blob(res)
        assert case_id not in blob and claim_id not in blob and "agency:alice" not in blob
        assert "alice-bureau" not in blob and "Alice 调查社" not in blob
        assert "登记局驻场核验官" not in blob and "独立复核席" not in blob

    # Service-identity subject: before registration/initialisation the default
    # agency is not shown as an existing service or having declared a limit.
    svc_before = credit.get_credit_history("public", "registry:default", as_of=T_BEFORE, limit=500)
    assert svc_before["records"] == []
    assert svc_before["subject"]["display_name"] is None
    assert svc_before["subject"]["linked_identities"] == [
        {"identity": "registry:default", "role": "service(query)", "source": "query_subject"}
    ]
    assert svc_before["subject"]["continuity"]["service_ids"] == []
    assert svc_before["guarantees"]["declared_liability_limit"] == []
    assert svc_before["guarantees"]["layers"]["registered"]["items"] == []
    assert "登记局驻场核验官" not in _blob(svc_before)
    assert any("initialized after this as_of" in c for c in svc_before["caveats"])

    # A non-prefixed service id is not classified as a service before its
    # registration instant (the service directory is filtered by created_at).
    bureau_before = credit.get_credit_history("public", "alice-bureau", as_of=T_BEFORE, limit=500)
    assert bureau_before["subject"]["kind"] == "user"
    assert bureau_before["subject"]["subject_id"] == "user:alice-bureau"
    assert bureau_before["records"] == []
    assert bureau_before["guarantees"]["declared_liability_limit"] == []
    assert "Alice 调查社" not in _blob(bureau_before)

    # Guarantee disclosure layers at the earlier cutoff are empty and the
    # default agency is not shown as registered or bonded at that time.
    g_public_before = credit.get_guarantee_disclosure("public", "registry:default", as_of=T_BEFORE)
    g_self_before = credit.get_guarantee_disclosure("user:subject", "user:subject", as_of=T_BEFORE)
    g_operator_before = credit.get_guarantee_disclosure("registry:default", "registry:default", as_of=T_BEFORE)
    for res in (g_public_before, g_self_before, g_operator_before):
        assert res["initialization"]["at_as_of"]["status"] == "before_world_initialization"
        assert res["initialization"]["at_as_of"]["world_initialized"] is False
        assert res["guarantees"]["declared_liability_limit"] == []
        assert res["guarantees"]["layers"]["registered"]["items"] == []
        assert any("initialized after this as_of" in c for c in res["caveats"])
        assert "登记局驻场核验官" not in _blob(res["guarantees"])
    assert g_public_before["selection"]["mode"] == "PUBLIC_ONLY"
    assert g_operator_before["guarantees"]["shared_bond_account"]["status"] == "not_disclosed_to_observer"

    # Statement / case reads: before issue/creation they use the existing
    # generic denial and never disclose the future claim or case.
    for observer in ("public", "user:subject", "user:mallory"):
        with pytest.raises(AttestationNotFoundError):
            svc.get_claim(observer, claim_id, as_of=T_BEFORE)
        with pytest.raises(AttestationNotFoundError):
            svc.get_case(observer, case_id, as_of=T_BEFORE)

    # Earlier economic clock for news-evidence claim resolution: generic denial.
    env.set_time(T_BEFORE)
    at_clock_before = NewsEvidenceService(event_store=SqliteEventStore()).reference_claim(
        "user:subject", claim_id=claim_id
    )
    assert at_clock_before["ok"] is False and at_clock_before["status"] == STATUS_UNAUTHORIZED
    assert claim_id not in _blob(at_clock_before)

    # At issue time (before public disclosure): case parties can read the
    # claim, the public still cannot (disclosure is later than the cutoff).
    env.set_time(T_ISSUE)
    party_at_issue = svc.get_claim("user:subject", claim_id, as_of=T_ISSUE)
    assert party_at_issue["claim_id"] == claim_id
    assert "evidence_refs" in party_at_issue
    public_at_issue = NewsEvidenceService(event_store=SqliteEventStore()).reference_claim(
        "public", claim_id=claim_id
    )
    assert public_at_issue["ok"] is False and public_at_issue["status"] == STATUS_UNAUTHORIZED

    # Case created at T_CASE is readable at T_CASE, not at T_BEFORE.
    at_creation = svc.get_case("user:subject", case_id, as_of=T_CASE)
    assert at_creation["case_id"] == case_id
    with pytest.raises(AttestationNotFoundError):
        svc.get_case("user:subject", case_id, as_of=T_BEFORE)

    # --- current / later views -------------------------------------------
    env.set_time(T_AFTER)
    public_after = credit.get_credit_history("public", "user:subject", as_of=T_AFTER, limit=500)
    self_after = credit.get_credit_history("user:subject", "user:subject", as_of=T_AFTER, limit=500)
    assert public_after["initialization"]["at_as_of"]["status"] == "initialized"
    assert not any("not initialized" in c.lower() for c in public_after["caveats"])
    assert not any("initialized after this as_of" in c for c in public_after["caveats"])
    assert claim_id in _blob(public_after) and case_id in _blob(public_after)
    assert any(
        r.get("classification") == "statement_found_in_scope" for r in public_after["records"]
    )
    assert self_after["coverage"]["visible_record_count"] > public_after["coverage"]["visible_record_count"]
    assert claim_id in _blob(self_after) and case_id in _blob(self_after)
    assert any(r.get("record_type") == "certification_case" for r in self_after["records"])

    # Service registration becomes visible at/after its real instant: default
    # agency metadata, operator bond snapshot and the player agency are shown.
    svc_after = credit.get_credit_history("public", "registry:default", as_of=T_AFTER, limit=500)
    assert svc_after["subject"]["display_name"] == "登记局驻场核验官"
    assert any(
        item["identity"] == "registry:default" and item.get("status_as_of") == "ACTIVE"
        for item in svc_after["subject"]["linked_identities"]
    )
    assert svc_after["subject"]["continuity"]["service_ids"] == ["registry:default"]
    assert [d["service_id"] for d in svc_after["guarantees"]["declared_liability_limit"]] == ["registry:default"]
    assert claim_id in _blob(svc_after)  # public statement issued by the default service
    assert any("initialized after this as_of" not in c for c in svc_after["caveats"])

    svc_agency_after = credit.get_credit_history("public", "alice-bureau", as_of=T_AFTER, limit=500)
    assert svc_agency_after["subject"]["kind"] == "service"
    assert svc_agency_after["subject"]["subject_id"] == "alice-bureau"
    assert svc_agency_after["subject"]["display_name"] == "Alice 调查社"
    assert [d["service_id"] for d in svc_agency_after["guarantees"]["declared_liability_limit"]] == ["alice-bureau"]

    # Guarantee disclosure: operator sees the real (zero-funded) shared bond
    # at/after initialisation; the public view never reveals it.
    g_operator_after = credit.get_guarantee_disclosure("registry:default", "registry:default", as_of=T_AFTER)
    bond = g_operator_after["guarantees"]["shared_bond_account"]
    assert g_operator_after["initialization"]["at_as_of"]["status"] == "initialized"
    assert bond["status"] == "visible_to_operator"
    account_view = bond["bond_accounts_as_of"][0]
    assert account_view["bond_account"] == "registry:default:bond"
    assert account_view["bonded_cash_as_of"] == 0.0
    assert account_view["active_reserved_as_of"] == 0.0
    assert account_view["available_as_of"] == 0.0
    assert g_operator_after["guarantees"]["declared_liability_limit"][0]["service_id"] == "registry:default"
    g_public_after = credit.get_guarantee_disclosure("public", "registry:default", as_of=T_AFTER)
    assert g_public_after["guarantees"]["shared_bond_account"]["status"] == "not_disclosed_to_observer"
    assert "registry:default:bond" not in _blob(g_public_after["guarantees"])
    assert g_public_after["guarantees"]["declared_liability_limit"][0]["service_id"] == "registry:default"

    # Current-clock statement/claim resolution at/after public disclosure.
    public_claim = NewsEvidenceService(event_store=SqliteEventStore()).reference_claim(
        "public", claim_id=claim_id
    )
    assert public_claim["ok"] is True and public_claim["status"] == STATUS_OK
    assert public_claim["item"]["snapshot"]["claim_id"] == claim_id
    party_claim = NewsEvidenceService(event_store=SqliteEventStore()).reference_claim(
        "user:subject", claim_id=claim_id
    )
    assert party_claim["ok"] is True
    assert svc.get_claim("public", claim_id, as_of=T_AFTER)["claim_id"] == claim_id

    # Read-only invariant over every query above: no writes, no adapter calls,
    # no schema/index changes.
    assert svc.adapter_call_count() == adapter_calls_before
    assert _db_snapshot() == counts_before
    assert _master_snapshot() == master_before

    # Reconnect/restart: historical and current views are stable and read-only.
    close_connection(room)
    room_id_var.set(room)
    public_after_restart = CreditHistoryService().get_credit_history(
        "public", "user:subject", as_of=T_AFTER, limit=500
    )
    assert public_after_restart == public_after
    before_restart = CreditHistoryService().get_credit_history(
        "public", "user:subject", as_of=T_BEFORE, limit=500
    )
    assert before_restart == public_before
    assert _db_snapshot() == counts_before
    assert _master_snapshot() == master_before
