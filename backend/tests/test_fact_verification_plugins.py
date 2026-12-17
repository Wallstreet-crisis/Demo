"""Design 18 E01/E02 plugin integration points for fact verification.

Exercises:
* attestation/world-fact plugin unavailability returns RECORD_UNAVAILABLE with
  the documented plugin point and does not create schema or block other facts;
* a registered fake adapter (public API) for statement issuance: safe claim
  fields only, version/correction provenance, principal mismatch, period,
  generic denial for missing/unauthorized claims;
* lazy module probes matching the separately owned interfaces:
  ``services.attestation_registry.AttestationRegistry.get_claim/list_claims``
  and ``services.world_facts.get_fact/get_fact_state``;
* the real ``services.world_facts`` implementation end-to-end (candidate ->
  undisclosed occurrence -> published report) including knowledge cutoff and
  read-only verification;
* fake world-fact adapter: public vs internal views, candidate/future branch,
  undisclosed, retracted, missing/denied and period not-due semantics.

All rooms are isolated SQLite databases under ``tmp_path``; no network/model.
"""
from __future__ import annotations

import json
import sys
import types
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from ifrontier.app import room_meta as room_meta_module
from ifrontier.infra.sqlite import db as sqlite_db
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import create_account
from ifrontier.infra.sqlite.schema import init_schema
from ifrontier.services import evidence_sources as ev
from ifrontier.services import fact_verification as fv
from ifrontier.services.contracts import ContractService
from ifrontier.services.fact_verification import (
    FactQueryError,
    investigate,
    verify_contract_execution,
    verify_statement_issued,
    verify_world_event,
)
from ifrontier.services.news import NewsService

T0 = "2026-12-17T10:00:00+00:00"
T1 = "2026-12-17T11:00:00+00:00"
T2 = "2026-12-17T12:00:00+00:00"
T3 = "2026-12-17T13:00:00+00:00"
T4 = "2026-12-17T14:00:00+00:00"


def _dt(value: str):
    from datetime import datetime

    return datetime.fromisoformat(value)


def _blob(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _json_safe(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


@pytest.fixture(autouse=True)
def _isolated_adapters(monkeypatch):
    monkeypatch.setattr(ev, "_ADAPTERS", {})


@pytest.fixture
def env(tmp_path, monkeypatch):
    base = tmp_path / "fact-plugin-rooms"
    base.mkdir(parents=True, exist_ok=True)

    def _db_path(rid: str) -> Path:
        room_dir = base / rid
        room_dir.mkdir(parents=True, exist_ok=True)
        return room_dir / "ledger.db"

    monkeypatch.setattr(sqlite_db, "_get_db_path", _db_path)
    monkeypatch.setattr(room_meta_module, "get_room_meta_path", lambda rid: base / f"{rid}-meta.json")
    monkeypatch.setattr(room_meta_module, "get_rooms_dir", lambda: base)
    monkeypatch.setattr(room_meta_module, "get_legacy_db_path", lambda: base / "legacy.db")
    monkeypatch.setenv("IF_GAME_TIME_ENABLED", "false")
    monkeypatch.setenv("IF_GAME_NOW_UTC", T0)
    monkeypatch.setenv("IF_AUTH_REQUIRED", "0")
    for key in (
        "IF_GAME_EPOCH_UTC", "IF_SECONDS_PER_GAME_DAY", "IF_GAME_TIME_SPEED_MULTIPLIER",
        "IF_TRADING_RATIO", "IF_CLOSING_BUFFER_RATIO", "IF_HOLIDAY_EVERY_DAYS",
        "IF_HOLIDAY_LENGTH_DAYS", "IF_GAME_TIME_PAUSED", "IF_GAME_CLOCK_ANCHOR_REAL_UTC",
        "IF_GAME_CLOCK_ANCHOR_LOGICAL_UTC", "IF_GAME_CLOCK_ANCHOR_SPEED_MULTIPLIER",
    ):
        monkeypatch.delenv(key, raising=False)

    class _Env:
        rooms: list[str] = []

        def new_room(self) -> str:
            rid = f"factplug-{uuid4().hex[:12]}"
            room_id_var.set(rid)
            init_schema()
            self.rooms.append(rid)
            for account_id, cash in (
                ("user:alice", 100000.0), ("user:bob", 100000.0), ("user:carol", 100000.0), ("user:rep", 100000.0),
                ("user:client", 100000.0), ("user:subject", 100000.0),
            ):
                create_account(account_id, owner_type="user", initial_cash=cash)
            return rid

        def set_now(self, iso: str) -> None:
            monkeypatch.setenv("IF_GAME_NOW_UTC", iso)

        @contextmanager
        def use(self, room: str):
            token = room_id_var.set(room)
            try:
                yield
            finally:
                room_id_var.reset(token)

    state = _Env()
    try:
        state.new_room()  # keeps room_id_var valid even before the first explicit call
        yield state
    finally:
        for rid in state.rooms:
            close_connection(rid)
        room_id_var.set("default")


def _make_cash_contract(env) -> str:
    env.set_now(T1)
    svc = ContractService(SqliteEventStore())
    cid = svc.create_contract(
        kind="CUSTOM", title="plugin isolation payment",
        terms={"rules": [{
            "rule_id": "r_pay", "schedule": {"type": "once"}, "condition": True,
            "actions": {"transfers": [{"from": "user:alice", "to": "user:bob", "asset_type": "CASH", "symbol": "CASH", "quantity": 400.0}]},
        }]},
        parties=["user:alice", "user:bob"], required_signers=["user:alice", "user:bob"], actor_id="user:alice",
    )
    svc.sign_contract(contract_id=cid, signer="user:alice")
    svc.sign_contract(contract_id=cid, signer="user:bob")
    svc.activate_contract(contract_id=cid, actor_id="user:alice")
    svc.run_rules(contract_id=cid, actor_id="user:alice")
    env.set_now(T2)
    return cid


def _tables() -> list[str]:
    return [str(r["name"]) for r in ev.fetchall("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]


# ---------------------------------------------------------------------------
# 1. Unavailable plugins: structured plugin point, no schema writes, others work
# ---------------------------------------------------------------------------


def test_plugins_unavailable_return_record_unavailable_and_do_not_block_other_facts(env, monkeypatch):
    room = env.new_room()
    cid = _make_cash_contract(env)
    # Make every plugin import fail without touching the rest of the verifier.
    for name in (
        ev.WORLD_FACTS_MODULE, *ev.ATTESTATION_MODULES,
        "ifrontier.services.attestation", "ifrontier.services.attestation_reference",
        "ifrontier.services.attestation_adapters",
    ):
        monkeypatch.setitem(sys.modules, name, None)
    # Design 23 has init_schema() prebuild the plugin tables for new rooms.
    # Simulate a pre-revision room so this test still proves that unavailable
    # plugin paths never create plugin schema themselves.
    conn = get_connection()
    conn.execute("DROP TABLE IF EXISTS attestation_claims")
    conn.execute("DROP TABLE IF EXISTS world_fact_records")
    conn.commit()
    tables_before = _tables()

    statement = verify_statement_issued(
        "user:alice", principal="registry:default", claim_id="claim:1", as_of=T2
    )
    world = verify_world_event("public", fact_key="world:port:1", as_of=T2)
    for result, expected_modules in (
        (statement, ev.ATTESTATION_MODULES),
        (world, (ev.WORLD_FACTS_MODULE,)),
    ):
        _json_safe(result)
        assert result["status"] == "RECORD_UNAVAILABLE"
        assert result["outcome"] == {"occurred": None, "claim_true": None, "determination": "indeterminate"}
        assert result["provenance"] == [] and result["source_count"] == 0
        assert result["detail"]["available"] is False
        plugin = result["detail"]["plugin"]
        assert plugin["status"] == "adapter_not_available"
        assert tuple(plugin.get("modules", (plugin.get("module"),))) == tuple(expected_modules)
        assert "adapter_not_available" in result["coverage"]["gaps"]
        assert "not available" in result["explanation"]["summary"]

    # The plugin machinery neither creates plugin schema nor blocks existing fact types.
    assert _tables() == tables_before
    assert "attestation_claims" not in tables_before and "world_fact_records" not in tables_before
    other = verify_contract_execution("user:alice", contract_id=cid, as_of=T2)
    assert other["status"] == "CONFIRMED" and other["provenance"][0]["source_type"] == "contract_settlement"
    # Investigation works for authorized subjects and notes the missing statement adapter.
    inv = investigate("public", "issuer:AAA", as_of=T2)
    assert inv["status"] == "OK"
    assert "statement_adapter_unavailable" in inv["gaps"]
    assert _tables() == tables_before

    # register_adapter validation.
    with pytest.raises(FactQueryError):
        ev.register_adapter("account_payment", lambda req: {})
    with pytest.raises(FactQueryError):
        ev.register_adapter(ev.FACT_WORLD_EVENT, "not-callable")


# ---------------------------------------------------------------------------
# 2. Registered attestation adapter: fields, versions, permissions, periods
# ---------------------------------------------------------------------------


_CLAIM_MAIN = {
    "claim_id": "claim:2", "case_id": "case:1", "root_claim_id": "claim:1",
    "issuer_id": "registry:default", "signer_id": "signer:1",
    "statement_kind": "CORRECTION", "conclusion": "FOUND", "version": 2,
    "supersedes_claim_id": "claim:1", "corrects_claim_id": "claim:1",
    "proposition_id": "prop:tech-support", "proposition_text": "support was provided",
    "protocol_version": "proto-v1", "issued_at": T1, "effective_from": T1,
    "disclosed_at": T1, "valid_until": T4,
    "validity_status": "ACTIVE", "visibility": "public", "investigated": True,
    "challengeable_until": T2, "public_summary": "Corrected report: support found.",
    # Evidence/material content and references must never be copied into fact results.
    "evidence_refs": ["material:secret:1"],
    "materials": [{"material_id": "material:secret:1", "content": {"raw": "RAW MATERIAL SECRET"}}],
    "evidence": {"raw": "RAW EVIDENCE SECRET"},
}
_CLAIM_OTHER = {
    **_CLAIM_MAIN, "claim_id": "claim:3", "issuer_id": "registry:other", "signer_id": "signer:2",
    "statement_kind": "PERIOD_REPORT", "conclusion": "NOT_FOUND", "version": 1,
    "supersedes_claim_id": None, "corrects_claim_id": None, "public_summary": "Other report",
}
_CLAIM_OLD = {
    **_CLAIM_MAIN, "claim_id": "claim:1", "root_claim_id": "claim:1", "statement_kind": "PERIOD_REPORT",
    "conclusion": "NOT_FOUND", "version": 1, "supersedes_claim_id": None, "corrects_claim_id": None,
    "issued_at": T0, "effective_from": T0, "disclosed_at": None, "visibility": "case",
    "public_summary": "Original report",
}


def test_registered_attestation_adapter_provenance_versions_and_generic_denial(env):
    room = env.new_room()
    env.set_now(T2)
    requests: list[dict] = []

    def fake(request: dict):
        requests.append(dict(request))
        cid = request.get("claim_id")
        if cid == "claim:2":
            return {"_adapter": "attestation", "claims": [dict(_CLAIM_MAIN)]}
        if cid == "claim:3":
            return {"_adapter": "attestation", "claims": [dict(_CLAIM_OTHER)]}
        if request.get("case_id") == "case:1":
            return {"_adapter": "attestation", "claims": [dict(_CLAIM_MAIN), dict(_CLAIM_OTHER), dict(_CLAIM_OLD)]}
        return {"_adapter": "attestation", "not_found": True}

    ev.register_adapter(ev.FACT_STATEMENT_ISSUED, fake)

    # Positive: principal matches issuer; safe claim fields, version and correction chain retained.
    result = verify_statement_issued(
        "user:alice", principal="REGISTRY:DEFAULT ", claim_id="claim:2",
        period={"from": T0, "to": T2}, as_of=T2,
    )
    _json_safe(result)
    assert result["status"] == "CONFIRMED" and result["outcome"]["occurred"] is True
    assert result["object"] == {"principal": "registry:default", "claim_id": "claim:2", "case_id": None, "via_contract_id": None}
    assert result["detail"]["matched_claims"][0]["claim"]["claim_id"] == "claim:2"
    assert result["detail"]["matched_claims"][0]["claim"]["conclusion"] == "FOUND"
    assert result["detail"]["matched_claims"][0]["claim"]["version"] == 2
    prov = result["provenance"]
    assert len(prov) == 1 and prov[0]["source_type"] == "attestation_claim"
    assert prov[0]["source_id"] == "claim:2" and prov[0]["version"] == 2
    assert prov[0]["relation"] == "correction"
    assert prov[0]["supersedes"] == "claim:1" and prov[0]["corrects"] == "claim:1"
    assert prov[0]["occurred_at"] == T1 and prov[0]["disclosed_at"] == T1
    assert prov[0]["visibility"] == "public" and prov[0]["authorization_scope"] == "public"
    assert prov[0]["source_identity"] == {"claim_id": "claim:2", "root_claim_id": "claim:1", "case_id": "case:1"}
    for secret in ("material:secret:1", "RAW MATERIAL SECRET", "RAW EVIDENCE SECRET", "evidence_refs", "materials"):
        assert secret not in _blob(result)
    assert requests[-1]["observer"] == "user:alice"
    assert requests[-1]["internal"] is False
    assert requests[-1]["claim_id"] == "claim:2"
    assert requests[-1]["as_of"] == _dt(T2)

    # Signer match also confirms the principal (stable role info).
    by_signer = verify_statement_issued("user:alice", principal="signer:1", claim_id="claim:2", as_of=T2)
    assert by_signer["status"] == "CONFIRMED"
    assert by_signer["detail"]["matched_claims"][0]["matched_role"] == "issuer_or_signer"

    # Readable claim by a different issuer: per-claim record is authoritative -> confirmed negative,
    # with the readable claim in provenance (no hidden existence oracle).
    mismatch = verify_statement_issued("user:alice", principal="registry:default", claim_id="claim:3", as_of=T2)
    assert mismatch["status"] == "CONFIRMED_NOT_OCCURRED_WITHIN_COVERAGE"
    assert mismatch["reason_code"] == "principal_mismatch"
    assert mismatch["outcome"] == {"occurred": False, "claim_true": False, "determination": "negative"}
    assert mismatch["provenance"][0]["source_id"] == "claim:3"
    assert mismatch["detail"]["readable_claims"][0]["issuer_id"] == "registry:other"
    assert "RAW EVIDENCE SECRET" not in _blob(mismatch)

    # Issued outside an explicit period: confirmed negative for that claim record.
    outside = verify_statement_issued(
        "user:alice", principal="registry:default", claim_id="claim:2",
        period={"from": T2, "to": T3}, as_of=T3,
    )
    assert outside["status"] == "CONFIRMED_NOT_OCCURRED_WITHIN_COVERAGE"
    assert outside["reason_code"] == "issued_outside_period"
    assert outside["outcome"]["occurred"] is False
    # Unelapsed period: the T1 claim is outside [T2,T3) so the known issuance is still negative;
    # partial windows never turn a readable out-of-window claim into a future possibility.
    assert outside["provenance"][0]["occurred_at"] == T1

    # Missing and unauthorized are merged into one generic denial; no material/oral probe.
    secret = verify_statement_issued("user:alice", principal="registry:default", claim_id="claim:secret", as_of=T2)
    missing = verify_statement_issued("user:alice", principal="registry:default", claim_id="claim:none", as_of=T2)
    assert secret["status"] == missing["status"] == "UNAUTHORIZED"
    assert secret["provenance"] == missing["provenance"] == []
    assert "claim:secret" not in _blob({k: v for k, v in secret.items() if k != "object"})
    # The only difference is the caller-supplied object echo / query id; all other fields match.
    for key in ("status", "reason_code", "outcome", "detail", "provenance", "coverage", "unknowns", "explanation"):
        assert secret[key] == missing[key]

    # Case-level list: matched positive, readable claims retain versions; no match is limited CHECKED_NOT_FOUND.
    case_positive = verify_statement_issued(
        "user:alice", principal="registry:default", case_id="case:1",
        period={"from": T0, "to": T2}, as_of=T2,
    )
    assert case_positive["status"] == "CONFIRMED"
    assert case_positive["detail"]["matched_claims"][0]["claim"]["claim_id"] == "claim:2"
    assert case_positive["source_count"] == 3
    assert {p["source_id"] for p in case_positive["provenance"]} == {"claim:1", "claim:2", "claim:3"}
    assert "RAW MATERIAL SECRET" not in _blob(case_positive)
    case_none = verify_statement_issued(
        "user:alice", principal="registry:nobody", case_id="case:1",
        period={"from": T0, "to": T2}, as_of=T2,
    )
    assert case_none["status"] == "CHECKED_NOT_FOUND"
    assert case_none["outcome"]["occurred"] is None
    assert "claim_records_are_limited" in case_none["coverage"]["gaps"]
    assert len(case_none["detail"]["readable_claims"]) == 3

    # Internal trusted reader: request carries internal=True; evidence is still stripped.
    internal = verify_statement_issued("system:auditor", claim_id="claim:2", as_of=T2)
    assert internal["status"] == "CONFIRMED"
    assert requests[-1]["internal"] is True
    assert requests[-1]["observer"] == "system:auditor"
    assert "RAW EVIDENCE SECRET" not in _blob(internal)

    # Contract-referenced read: via_contract_id is forwarded to the registry.
    via = verify_statement_issued("user:alice", claim_id="claim:2", via_contract_id="contract:demo", as_of=T2)
    assert via["status"] == "CONFIRMED"
    assert requests[-1]["via_contract_id"] == "contract:demo"

    # Explicit AdapterNotAvailable from a registered adapter is also a clean RECORD_UNAVAILABLE.
    def unavailable(request: dict):
        raise ev.AdapterNotAvailable({"fact_type": ev.FACT_STATEMENT_ISSUED, "adapter": "attestation", "status": "disabled"})

    ev.register_adapter(ev.FACT_STATEMENT_ISSUED, unavailable)
    off = verify_statement_issued("user:alice", claim_id="claim:2", as_of=T2)
    assert off["status"] == "RECORD_UNAVAILABLE" and off["detail"]["plugin"]["status"] == "disabled"


# ---------------------------------------------------------------------------
# 3. Lazy attestation module adapter matches the registry interface
# ---------------------------------------------------------------------------


def test_lazy_attestation_module_probe(env, monkeypatch):
    calls: list[dict] = []

    class FakeNotFound(Exception):
        pass

    class FakeRegistry:
        def get_claim(self, observer, claim_id, *, as_of=None, contract_id=None):
            calls.append({"op": "get_claim", "observer": observer, "claim_id": claim_id, "contract_id": contract_id, "as_of": as_of})
            if claim_id == "claim:pub":
                return {**_CLAIM_MAIN, "claim_id": "claim:pub", "evidence_refs": ["mat:1"]}
            raise FakeNotFound("generic not found")

        def list_claims(self, observer, case_id, *, as_of=None):
            calls.append({"op": "list_claims", "observer": observer, "case_id": case_id, "as_of": as_of})
            if case_id == "case:1":
                return [{**_CLAIM_MAIN, "claim_id": "claim:pub"}]
            raise FakeNotFound("generic not found")

    registry_mod = types.ModuleType("ifrontier.services.attestation_registry")
    registry_mod.AttestationRegistry = FakeRegistry
    registry_mod.AttestationNotFoundError = FakeNotFound
    monkeypatch.setitem(sys.modules, "ifrontier.services.attestation_registry", registry_mod)
    monkeypatch.setitem(sys.modules, "ifrontier.services.attestation_services", None)
    monkeypatch.setattr(ev, "table_exists", lambda name: True)

    result = verify_statement_issued("user:alice", principal="registry:default", claim_id="claim:pub", via_contract_id="contract:9", as_of=T2)
    assert result["status"] == "CONFIRMED"
    assert calls[-1]["op"] == "get_claim"
    assert calls[-1]["observer"] == "user:alice" and calls[-1]["contract_id"] == "contract:9"
    assert "mat:1" not in _blob(result)

    # Internal trusted readers call the registry with observer=None.
    internal = verify_statement_issued("system:auditor", claim_id="claim:pub", as_of=T2)
    assert internal["status"] == "CONFIRMED"
    assert calls[-1]["observer"] is None

    # Generic not-found from the registry maps to UNAUTHORIZED for both secret and missing ids.
    denied = verify_statement_issued("user:alice", claim_id="claim:secret", as_of=T2)
    missing = verify_statement_issued("user:alice", claim_id="claim:none", as_of=T2)
    assert denied["status"] == missing["status"] == "UNAUTHORIZED"
    assert "claim:secret" not in _blob({k: v for k, v in denied.items() if k != "object"})

    case = verify_statement_issued("user:alice", case_id="case:1", principal="registry:default", as_of=T2)
    assert case["status"] == "CONFIRMED"
    assert calls[-1]["op"] == "list_claims" and calls[-1]["case_id"] == "case:1"

    # With the schema absent the lazy adapter reports RECORD_UNAVAILABLE and does not call the module.
    monkeypatch.setattr(ev, "table_exists", lambda name: False)
    calls_before = len(calls)
    absent = verify_statement_issued("user:alice", claim_id="claim:pub", as_of=T2)
    assert absent["status"] == "RECORD_UNAVAILABLE"
    assert absent["reason_code"] == "plugin_schema_not_initialized"
    assert len(calls) == calls_before


# ---------------------------------------------------------------------------
# 4. Registered world-fact adapter: public/internal, candidate, retracted
# ---------------------------------------------------------------------------


def _world_fact_payload(request: dict):
    key = str(request.get("fact_key") or "")
    internal = bool(request.get("internal"))
    if key == "world:port":
        if internal:
            return {"_adapter": "world_facts", "state": "UNDISCLOSED", "fact": {
                "fact_key": key, "status": "UNDISCLOSED", "happened": True, "version": 1,
                "record_id": "rec:port:1", "kind": "ACCIDENT", "subject": "port:harbor-7",
                "scope": ["port:harbor-7", "company:AAA"], "occurred_at": T1, "planned_at": None,
                "recorded_at": T1, "source_type": "HOST_EVENT", "visibility": "INTERNAL",
                "supersedes_record_id": None, "as_candidate": False, "published_version": None,
                "disclosed_at": None, "relation": "NEW", "publication_relation": None,
                "news_card_id": None, "news_variant_id": None, "public_fact_id": None,
                "attributes": {"severity": "major", "internal_marker": "ATTR SECRET"},
                "evidence": {"raw": "EVIDENCE SECRET"}, "source_ref": "host:secret",
            }}
        return {"_adapter": "world_facts", "state": "ABSENT", "fact": None}
    if key == "world:published":
        return {"_adapter": "world_facts", "state": "PUBLISHED", "fact": {
            "fact_key": key, "public_fact_id": "pub:port:1", "status": "PUBLISHED",
            "kind": "ACCIDENT", "subject": "port:harbor-7", "scope": ["port:harbor-7"],
            "occurred_at": T1, "disclosed_at": T2, "relation": "REPORTS", "version": 2,
            "summary": "Public accident report", "market_reference": None,
            "news_card_id": "card:1", "news_variant_id": "variant:1", "as_candidate": False,
            "happened": True, "record_id": "rec:port:1", "attributes": {"internal_marker": "ATTR SECRET"},
            "evidence": {"raw": "EVIDENCE SECRET"}, "source_ref": "host:secret",
        }}
    if key == "world:candidate":
        return {"_adapter": "world_facts", "state": "CANDIDATE", "fact": {
            "fact_key": key, "status": "CANDIDATE", "happened": False, "version": 1,
            "record_id": "rec:future:1", "kind": "ACCIDENT", "subject": "port:harbor-7",
            "scope": [], "occurred_at": None, "planned_at": T3, "recorded_at": T0,
            "source_type": "HOST_EVENT", "visibility": "INTERNAL", "as_candidate": True,
            "relation": "NEW", "attributes": {"branch": "storm"},
        }}
    if key == "world:retracted":
        return {"_adapter": "world_facts", "state": "RETRACTED", "fact": {
            "fact_key": key, "public_fact_id": "pub:retract:1", "status": "RETRACTED",
            "kind": "ACCIDENT", "subject": "port:harbor-7", "occurred_at": T1,
            "disclosed_at": T2, "relation": "RETRACTS", "version": 3, "summary": "Retracted report",
        }}
    if key == "world:denied":
        return {"_adapter": "world_facts", "denied": True}
    return {"_adapter": "world_facts", "state": "ABSENT", "fact": None}


def test_registered_world_adapter_public_internal_candidate_and_retraction(env):
    room = env.new_room()
    env.set_now(T2)
    requests: list[dict] = []

    def fake(request: dict):
        requests.append(dict(request))
        return _world_fact_payload(request)

    ev.register_adapter(ev.FACT_WORLD_EVENT, fake)

    # Public view: undisclosed/candidate fact is not readable and leaks nothing.
    public_undisclosed = verify_world_event("user:alice", fact_key="world:port", period={"from": T1, "to": T2}, as_of=T2)
    _json_safe(public_undisclosed)
    assert public_undisclosed["status"] == "CHECKED_NOT_FOUND"
    assert public_undisclosed["outcome"]["occurred"] is None
    assert public_undisclosed["provenance"] == []
    assert public_undisclosed["detail"]["public_record_available"] is False
    assert public_undisclosed["detail"]["internal_state_withheld"] is True
    blob = _blob(public_undisclosed)
    for secret in ("ATTR SECRET", "EVIDENCE SECRET", "host:secret", "UNDISCLOSED", "rec:port", "severity"):
        assert secret not in blob

    # Internal system view: undisclosed occurrence is confirmed, with no public disclosure yet.
    internal_undisclosed = verify_world_event(
        "system:auditor", fact_key="world:port", claim="occurred", period={"from": T1, "to": T2}, as_of=T2
    )
    assert internal_undisclosed["status"] == "CONFIRMED"
    assert internal_undisclosed["outcome"]["occurred"] is True
    assert internal_undisclosed["detail"]["state"] == "UNDISCLOSED" and internal_undisclosed["detail"]["internal"] is True
    assert internal_undisclosed["detail"]["fact"]["happened"] is True
    assert internal_undisclosed["provenance"][0]["source_type"] == "world_fact_record"
    assert internal_undisclosed["provenance"][0]["source_id"] == "rec:port:1"
    assert internal_undisclosed["provenance"][0]["visibility"] == "internal"
    assert "EVIDENCE SECRET" not in _blob(internal_undisclosed)
    # The internal observer asking about public disclosure gets a limited CHECKED_NOT_FOUND.
    internal_not_disclosed = verify_world_event("system:auditor", fact_key="world:port", claim="disclosed", as_of=T2)
    assert internal_not_disclosed["status"] == "CHECKED_NOT_FOUND"
    assert internal_not_disclosed["reason_code"] == "world_fact_not_disclosed"
    assert internal_not_disclosed["provenance"] == []
    assert "UNDISCLOSED" in _blob(internal_not_disclosed["detail"])

    # Public published report: confirmed occurred/disclosed, only public projection fields pass through.
    public_pub = verify_world_event("user:alice", fact_key="world:published", claim="occurred", period={"from": T1, "to": T2}, as_of=T2)
    assert public_pub["status"] == "CONFIRMED" and public_pub["outcome"]["occurred"] is True
    assert public_pub["detail"]["internal"] is False
    assert set(public_pub["detail"]["fact"]) <= set(fv._WORLD_PUBLIC_FIELDS)
    assert public_pub["detail"]["fact"]["public_fact_id"] == "pub:port:1"
    assert public_pub["detail"]["fact"]["relation"] == "REPORTS" and public_pub["detail"]["fact"]["version"] == 2
    prov = public_pub["provenance"][0]
    assert prov["source_type"] == "world_fact_publication" and prov["source_id"] == "pub:port:1"
    assert prov["visibility"] == "public" and prov["relation"] == "reports"
    assert prov["occurred_at"] == T1 and prov["disclosed_at"] == T2 and prov["acquired_at"] == T2
    blob = _blob(public_pub)
    for secret in ("ATTR SECRET", "EVIDENCE SECRET", "host:secret", "severity", "record_id"):
        assert secret not in blob
    # Disclosure claim uses disclosed_at and half-open period.
    disclosed = verify_world_event("user:alice", fact_key="world:published", claim="disclosed", period={"from": T2, "to": T3}, as_of=T2)
    assert disclosed["status"] == "CONFIRMED"
    outside_disclosure = verify_world_event("user:alice", fact_key="world:published", claim="disclosed", period={"from": T0, "to": T2}, as_of=T2)
    assert outside_disclosure["status"] == "CHECKED_NOT_FOUND"
    outside_occurrence = verify_world_event("user:alice", fact_key="world:published", claim="occurred", period={"from": T0, "to": T1}, as_of=T2)
    assert outside_occurrence["status"] == "CHECKED_NOT_FOUND"

    # Public candidate / future branch: never readable as occurred.
    public_candidate = verify_world_event("user:alice", fact_key="world:candidate", as_of=T2)
    assert public_candidate["status"] == "CHECKED_NOT_FOUND" and public_candidate["outcome"]["occurred"] is None
    assert public_candidate["provenance"] == []
    assert "storm" not in _blob(public_candidate) and "CANDIDATE" not in _blob(public_candidate)

    # Internal candidate: NOT_YET_DUE, occurred false, candidate flag; never merged into occurred truth.
    internal_candidate = verify_world_event("system:auditor", fact_key="world:candidate", as_of=T2)
    assert internal_candidate["status"] == "NOT_YET_DUE"
    assert internal_candidate["reason_code"] == "world_candidate_not_yet_occurred"
    assert internal_candidate["outcome"]["occurred"] is False
    assert internal_candidate["detail"]["candidate"] is True and internal_candidate["detail"]["state"] == "CANDIDATE"
    assert internal_candidate["provenance"][0]["source_type"] == "world_fact_record"
    assert "storm" not in _blob(internal_candidate)  # minimal internal whitelist; no attributes/evidence

    # Retraction: not treated as a confirmed occurrence; public sees limited record.
    public_retracted = verify_world_event("user:alice", fact_key="world:retracted", as_of=T3)
    assert public_retracted["status"] == "CHECKED_NOT_FOUND"
    assert public_retracted["reason_code"] == "world_fact_retracted"
    assert public_retracted["outcome"]["occurred"] is None
    assert public_retracted["detail"]["state"] == "RETRACTED"
    internal_retracted = verify_world_event("system:auditor", fact_key="world:retracted", as_of=T3)
    assert internal_retracted["status"] == "INSUFFICIENT_EVIDENCE"
    assert internal_retracted["reason_code"] == "world_fact_retracted"

    # Internal published event occurring outside the period: conclusive negative within coverage.
    internal_outside = verify_world_event(
        "system:auditor", fact_key="world:published", claim="occurred", period={"from": T2, "to": T3}, as_of=T3
    )
    assert internal_outside["status"] == "CONFIRMED_NOT_OCCURRED_WITHIN_COVERAGE"
    assert internal_outside["reason_code"] == "occurred_outside_period"
    assert internal_outside["outcome"]["occurred"] is False
    assert internal_outside["coverage"]["complete"] is True
    # Unelapsed partial period with recorded occurrence earlier than the window: NOT_YET_DUE.
    internal_not_due = verify_world_event(
        "system:auditor", fact_key="world:published", claim="occurred", period={"from": T2, "to": T3}, as_of=T2
    )
    assert internal_not_due["status"] == "NOT_YET_DUE"

    # Denied/missing from the plugin: generic UNAUTHORIZED; absent record: limited CHECKED_NOT_FOUND.
    denied = verify_world_event("user:alice", fact_key="world:denied", as_of=T2)
    assert denied["status"] == "UNAUTHORIZED"
    public_missing = verify_world_event("user:alice", fact_key="world:missing", as_of=T2)
    assert public_missing["status"] == "CHECKED_NOT_FOUND"
    assert public_missing["reason_code"] == "no_public_world_fact_record"
    internal_missing = verify_world_event("system:auditor", fact_key="world:missing", as_of=T2)
    assert internal_missing["status"] == "CHECKED_NOT_FOUND"
    assert internal_missing["reason_code"] == "world_fact_not_found"
    assert requests[-2]["internal"] is False  # public_missing request
    internal_port = verify_world_event("system:auditor", fact_key="world:port", as_of=T2)
    assert internal_port["status"] == "CONFIRMED"
    assert requests[-1]["internal"] is True


# ---------------------------------------------------------------------------
# 5. Lazy world_facts module probe matches get_fact/get_fact_state
# ---------------------------------------------------------------------------


def test_lazy_world_facts_module_probe(env, monkeypatch):
    calls: list[dict] = []

    class FakeAccessError(Exception):
        pass

    def fake_module():
        mod = types.ModuleType("ifrontier.services.world_facts")

        def get_fact_state(fact_key, *, as_of=None, audience="public"):
            calls.append({"fn": "get_fact_state", "key": fact_key, "audience": audience})
            if fact_key == "world:internal":
                return "UNDISCLOSED" if audience == "internal" else "ABSENT"
            if fact_key == "world:boom":
                raise RuntimeError("adapter exploded")
            return "ABSENT"

        def get_fact(fact_key, *, audience="public", observer=None, as_of=None):
            calls.append({"fn": "get_fact", "key": fact_key, "audience": audience, "observer": observer})
            if fact_key == "world:internal":
                if audience == "internal":
                    return {
                        "fact_key": fact_key, "status": "UNDISCLOSED", "happened": True, "version": 1,
                        "record_id": "rec:internal", "kind": "ACCIDENT", "subject": "port:x",
                        "scope": [], "occurred_at": T1, "planned_at": None, "recorded_at": T1,
                        "source_type": "HOST_EVENT", "visibility": "INTERNAL", "as_candidate": False,
                        "relation": "NEW", "publication_relation": None, "public_fact_id": None,
                    }
                return None
            if fact_key == "world:access":
                raise FakeAccessError("denied")
            if fact_key == "world:boom":
                raise RuntimeError("adapter exploded")
            return None

        mod.get_fact_state = get_fact_state
        mod.get_fact = get_fact
        return mod

    monkeypatch.setitem(sys.modules, "ifrontier.services.world_facts", fake_module())
    monkeypatch.setattr(ev, "table_exists", lambda name: True)

    internal = verify_world_event("system:auditor", fact_key="world:internal", claim="occurred", period={"from": T1, "to": T2}, as_of=T2)
    assert internal["status"] == "CONFIRMED"
    assert internal["detail"]["state"] == "UNDISCLOSED"
    assert any(c["fn"] == "get_fact" and c["audience"] == "internal" for c in calls)
    assert any(c["fn"] == "get_fact_state" and c["audience"] == "internal" for c in calls)

    public = verify_world_event("user:alice", fact_key="world:internal", as_of=T2)
    assert public["status"] == "CHECKED_NOT_FOUND"
    assert any(c["fn"] == "get_fact" and c["audience"] == "public" for c in calls)
    assert "UNDISCLOSED" not in _blob(public)

    # Plugin access error maps to generic denial (not RECORD_UNAVAILABLE).
    access = verify_world_event("user:alice", fact_key="world:access", as_of=T2)
    assert access["status"] == "UNAUTHORIZED"

    # Arbitrary plugin failure keeps other fact types working and reports plugin info.
    broken = verify_world_event("user:alice", fact_key="world:boom", as_of=T2)
    assert broken["status"] == "RECORD_UNAVAILABLE"
    assert broken["reason_code"] == "adapter_not_available"
    assert broken["detail"]["plugin"]["fact_type"] == ev.FACT_WORLD_EVENT
    assert "error" in broken["detail"]["plugin"]
    assert "adapter_not_available" in broken["coverage"]["gaps"]

    # Missing schema never creates plugin tables or calls the module.
    monkeypatch.setattr(ev, "table_exists", lambda name: False)
    before = len(calls)
    absent = verify_world_event("user:alice", fact_key="world:internal", as_of=T2)
    assert absent["status"] == "RECORD_UNAVAILABLE"
    assert absent["reason_code"] == "plugin_schema_not_initialized"
    assert len(calls) == before


# ---------------------------------------------------------------------------
# 6. Real world_facts integration (candidate -> undisclosed -> published)
# ---------------------------------------------------------------------------


def test_real_world_facts_adapter_candidate_undisclosed_published_and_read_only(env):
    world_facts = pytest.importorskip("ifrontier.services.world_facts")
    room = env.new_room()
    env.set_now(T0)
    news = NewsService(SqliteEventStore())
    svc = world_facts.WorldFactsService(event_store=SqliteEventStore(), news_service=news)
    key = "world:fv:harbor-accident"

    # Record a future candidate branch at T0 (host evidence); public/candidate never reads as occurred.
    candidate = svc.record_candidate(
        key, kind="ACCIDENT", subject="port:harbor-7", planned_at=_dt(T2),
        scope=["port:harbor-7", "company:AAA"],
        attributes={"severity": "planned", "internal_marker": "PLAN ATTR SECRET"},
        evidence={"raw": "PLAN EVIDENCE SECRET"}, source_ref="host:plan:fv", now=_dt(T0),
    )
    assert candidate.current_status == "CANDIDATE"
    env.set_now(T1)
    public_cand = verify_world_event("user:alice", fact_key=key, as_of=T1)
    assert public_cand["status"] == "CHECKED_NOT_FOUND"
    assert "PLAN ATTR SECRET" not in _blob(public_cand) and "PLAN EVIDENCE SECRET" not in _blob(public_cand)
    internal_cand = verify_world_event("system:auditor", fact_key=key, as_of=T1)
    assert internal_cand["status"] == "NOT_YET_DUE"
    assert internal_cand["detail"]["candidate"] is True and internal_cand["outcome"]["occurred"] is False

    # Occurrence becomes real at T1 but is not disclosed yet.
    env.set_now(T1)
    recorded = svc.record_fact(
        key, kind="ACCIDENT", subject="port:harbor-7", occurred_at=_dt(T1),
        scope=["port:harbor-7", "company:AAA"],
        attributes={"severity": "major", "internal_marker": "OCCURRED ATTR SECRET"},
        evidence={"raw": "OCCURRED EVIDENCE SECRET"}, source_ref="host:accident:fv", now=_dt(T1),
    )
    assert recorded.applied is True
    env.set_now(T2)
    internal_occ = verify_world_event(
        "system:auditor", fact_key=key, claim="occurred", period={"from": T1, "to": T2}, as_of=T2
    )
    assert internal_occ["status"] == "CONFIRMED"
    assert internal_occ["detail"]["state"] == "UNDISCLOSED" and internal_occ["detail"]["internal"] is True
    assert internal_occ["provenance"][0]["source_type"] == "world_fact_record"
    blob = _blob(internal_occ)
    assert "OCCURRED ATTR SECRET" not in blob and "OCCURRED EVIDENCE SECRET" not in blob
    public_undisclosed = verify_world_event("user:alice", fact_key=key, as_of=T2)
    assert public_undisclosed["status"] == "CHECKED_NOT_FOUND"
    hidden_blob = _blob({k: v for k, v in public_undisclosed.items() if k != "object"})
    assert "OCCURRED" not in hidden_blob and "harbor" not in hidden_blob and "major" not in hidden_blob
    internal_disclosed = verify_world_event("system:auditor", fact_key=key, claim="disclosed", as_of=T2)
    assert internal_disclosed["status"] == "CHECKED_NOT_FOUND"
    assert internal_disclosed["reason_code"] == "world_fact_not_disclosed"

    # Publish an approved public report at T2; an earlier-as-of public view still cannot see it.
    published = svc.publish_fact(
        key, disclosed_at=_dt(T2), now=_dt(T2),
        summary="Harbor accident confirmed by port authority", kind="WORLD_EVENT",
        symbols=["AAA"], tags=["world_fact"],
    )
    assert published.status == "PUBLISHED"
    env.set_now(T2)
    old_public = verify_world_event("public", fact_key=key, as_of=T1)
    assert old_public["status"] == "CHECKED_NOT_FOUND"
    assert "Harbor accident" not in _blob(old_public)
    public_now = verify_world_event("public", fact_key=key, claim="occurred", period={"from": T1, "to": T2}, as_of=T2)
    assert public_now["status"] == "CONFIRMED" and public_now["outcome"]["occurred"] is True
    assert public_now["detail"]["internal"] is False and public_now["detail"]["state"] == "PUBLISHED"
    assert public_now["provenance"][0]["source_type"] == "world_fact_publication"
    assert public_now["provenance"][0]["visibility"] == "public"
    pblob = _blob(public_now)
    for secret in ("OCCURRED ATTR SECRET", "OCCURRED EVIDENCE SECRET", "host:accident:fv", "rec:"):
        assert secret not in pblob
    public_disclosed = verify_world_event("public", fact_key=key, claim="disclosed", period={"from": T2, "to": T3}, as_of=T2)
    assert public_disclosed["status"] == "CONFIRMED"
    # Read-only verification: fingerprint of fact/event/news/account rows is unchanged by verify calls.
    conn = get_connection()
    tables = ("world_fact_records", "world_fact_publications", "world_plot_candidates", "events", "news", "news_deliveries", "accounts")
    before = {t: sorted(tuple(str(v) for v in tuple(r)) for r in conn.execute(f"SELECT * FROM {t}").fetchall()) for t in tables}
    for call in (
        lambda: verify_world_event("public", fact_key=key, claim="occurred", as_of=T2),
        lambda: verify_world_event("system:auditor", fact_key=key, claim="occurred", as_of=T2),
        lambda: verify_world_event("system:auditor", fact_key=key, claim="disclosed", as_of=T2),
        lambda: investigate("public", "issuer:AAA", as_of=T2),
    ):
        _json_safe(call())
    after = {t: sorted(tuple(str(v) for v in tuple(r)) for r in conn.execute(f"SELECT * FROM {t}").fetchall()) for t in tables}
    assert after == before


# ---------------------------------------------------------------------------
# 7. Real attestation registry integration (claim issuance, correction, as-of)
# ---------------------------------------------------------------------------


def test_real_attestation_claim_adapter_versions_as_of_and_read_only(env):
    af = pytest.importorskip("attestation_fixture")
    room = env.new_room()
    env.set_now(af.T1)
    svc = af.AttestationService()
    request = af.base_request(mode="EXCEPTION", challenge_window_seconds=600, fee=0.0)
    case_id = af.open_case(svc, request=request, request_key="fv-real-1", now=af.T1)
    submitted = svc.submit_material(
        case_id=case_id, actor_id="user:client", title="payment records",
        text="consulting invoice", content={"signals": ["violation"], "trigger": True},
        request_key="fv-mat-1", now=af.T1,
    )
    material_id = submitted["material_id"]
    t1_30 = "2026-12-17T10:30:00+00:00"
    report = svc.tick(now=t1_30)
    claim_old = report["exception_reports"][0]["claim_id"]
    # The preparation tick legitimately issued the exception report through the
    # offline adapter once.  That persisted call (and only that call) is the
    # baseline for the read-only assertions below; every verification read must
    # add zero adapter calls of its own.
    assert report["adapter_calls"] == svc.adapter_call_count() == 1

    # Case reader (client) can verify the claim; evidence references/contents are stripped.
    old_view = verify_statement_issued(
        "user:client", principal="registry:default", claim_id=claim_old,
        period={"from": af.T1, "to": af.T2}, as_of=af.T2,
    )
    _json_safe(old_view)
    assert old_view["status"] == "CONFIRMED" and old_view["outcome"]["occurred"] is True
    claim = old_view["detail"]["matched_claims"][0]["claim"]
    assert claim["claim_id"] == claim_old and claim["version"] == 1
    assert claim["conclusion"] == "FOUND" and claim["validity_status"] == "ACTIVE"
    assert "evidence_refs" not in claim and "evidence" not in claim and "materials" not in claim
    assert material_id not in _blob(old_view)
    prov = old_view["provenance"][0]
    assert prov["source_type"] == "attestation_claim" and prov["source_id"] == claim_old
    assert prov["occurred_at"] == t1_30 and prov["version"] == 1
    assert prov["relation"] == "original" and prov["supersedes"] is None

    # Public observer cannot read the case-only claim; missing/secret are merged into generic denial.
    outsider = verify_statement_issued("user:alice", claim_id=claim_old, as_of=af.T2)
    missing = verify_statement_issued("user:alice", claim_id="claim:does-not-exist", as_of=af.T2)
    assert outsider["status"] == missing["status"] == "UNAUTHORIZED"
    for key in ("status", "reason_code", "outcome", "detail", "provenance", "coverage", "unknowns", "explanation"):
        assert outsider[key] == missing[key]
    assert claim_old not in _blob({k: v for k, v in outsider.items() if k != "object"})
    # Trusted internal reader can still read the claim; evidence refs are never copied into fact results.
    internal = verify_statement_issued("system:auditor", claim_id=claim_old, as_of=af.T2)
    assert internal["status"] == "CONFIRMED"
    assert material_id not in _blob(internal)
    # Unelapsed later period: the claim was issued before the requested window -> confirmed negative for that window.
    outside = verify_statement_issued(
        "user:client", principal="registry:default", claim_id=claim_old,
        period={"from": af.T2, "to": af.T3}, as_of=af.T2,
    )
    assert outside["status"] == "CONFIRMED_NOT_OCCURRED_WITHIN_COVERAGE"
    assert outside["reason_code"] == "issued_outside_period"

    # The agency proactively corrects the statement at T3: new version appended, old retained.
    env.set_now(af.T3)
    correction = svc.correct_statement(
        case_id=case_id, actor_id="registry:default", new_conclusion="NOT_FOUND",
        reason="the invoice was unrelated consulting", evidence_refs=[material_id],
        request_key="fv-correct-1", now=af.T3,
    )
    claim_new = correction["claim_id"]
    assert correction["version"] == 2 and correction["supersedes_claim_id"] == claim_old
    env.set_now(af.T4)

    new_view = verify_statement_issued(
        "user:client", principal="registry:default", claim_id=claim_new,
        period={"from": af.T3, "to": af.T4}, as_of=af.T4,
    )
    assert new_view["status"] == "CONFIRMED"
    new_claim = new_view["detail"]["matched_claims"][0]["claim"]
    assert new_claim["version"] == 2 and new_claim["statement_kind"] == "CORRECTION"
    assert new_claim["conclusion"] == "NOT_FOUND" and new_claim["corrects_claim_id"] == claim_old
    nprov = new_view["provenance"][0]
    assert nprov["version"] == 2 and nprov["relation"] == "correction"
    assert nprov["supersedes"] == claim_old and nprov["corrects"] == claim_old
    assert nprov["occurred_at"] == af.T3
    assert material_id not in _blob(new_view)

    # New as_of: the old version is still readable but marked SUPERSEDED and links to the correction.
    old_at_new = verify_statement_issued("user:client", claim_id=claim_old, as_of=af.T4)
    assert old_at_new["status"] == "CONFIRMED"
    old_claim = old_at_new["detail"]["matched_claims"][0]["claim"]
    assert old_claim["version"] == 1 and old_claim["validity_status"] == "SUPERSEDED"
    assert old_claim["superseded_by_claim_id"] == claim_new
    assert old_at_new["provenance"][0]["version"] == 1
    # Old as_of view: the correction did not exist yet; event history is not rewritten.
    old_at_old = verify_statement_issued("user:client", claim_id=claim_old, as_of=t1_30)
    old_claim_at_old = old_at_old["detail"]["matched_claims"][0]["claim"]
    assert old_claim_at_old["validity_status"] == "ACTIVE"
    assert old_claim_at_old["superseded_by_claim_id"] is None

    # Claim issuance version chain reaches the root; period boundary around t1_30 is half-open.
    boundary = verify_statement_issued(
        "user:client", principal="registry:default", claim_id=claim_old,
        period={"from": af.T1, "to": t1_30}, as_of=af.T4,
    )
    assert boundary["status"] == "CONFIRMED_NOT_OCCURRED_WITHIN_COVERAGE"
    assert boundary["reason_code"] == "issued_outside_period"
    inside = verify_statement_issued(
        "user:client", principal="registry:default", claim_id=claim_old,
        period={"from": t1_30, "to": af.T2}, as_of=af.T4,
    )
    assert inside["status"] == "CONFIRMED"

    # Fact verification is pure read: no adapter invocations and no new attestation rows/events/cash movements.
    conn = get_connection()
    tables = (
        "attestation_claims", "attestation_cases", "attestation_materials",
        "attestation_adapter_calls", "events", "accounts", "ledger_entries",
    )
    rows_before = {t: sorted(tuple(str(v) for v in tuple(r)) for r in conn.execute(f"SELECT * FROM {t}").fetchall()) for t in tables}
    calls_before = svc.adapter_call_count()
    # The correction is a manual append and adds no adapter call either.
    assert calls_before == report["adapter_calls"] == 1
    for call in (
        lambda: verify_statement_issued("user:client", claim_id=claim_new, as_of=af.T4),
        lambda: verify_statement_issued("user:client", claim_id=claim_old, as_of=af.T4),
        lambda: verify_statement_issued("system:auditor", claim_id=claim_old, as_of=af.T2),
        lambda: verify_statement_issued("user:alice", claim_id=claim_old, as_of=af.T4),
    ):
        _json_safe(call())
        assert svc.adapter_call_count() == calls_before
    rows_after = {t: sorted(tuple(str(v) for v in tuple(r)) for r in conn.execute(f"SELECT * FROM {t}").fetchall()) for t in tables}
    assert rows_after == rows_before
    # Pure read: adapter call count is unchanged by verification (zero new calls;
    # the single earlier call belongs to the fixture's exception-report tick).
    assert svc.adapter_call_count() == calls_before == 1
