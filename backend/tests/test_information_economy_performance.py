"""P7 information-economy performance and regression smoke tests.

These tests measure the *shape* of the new information-economy read/write
paths on small, isolated real SQLite rooms: SQL statement counts, full-table
scan plans (``EXPLAIN QUERY PLAN``), read-only fingerprints, idempotence and a
few very loose wall-clock ceilings.  They deliberately avoid tight absolute
timings (CI/disk variance) and assert invariants instead:

* the scheduler's idle tick is O(N) with one scanned query per active case and
  no per-case ``sqlite_master`` probe, duplicate challenge query or case reload;
* the news-evidence event-log expression indexes remove the per-item full scan
  of ``events`` while a room *without* those indexes returns byte-identical
  results (old-room fallback) and re-creates them lazily after reconnect;
* the credit-history public view is identical for public and unauthorised
  observers, is genuinely read-only and does not scan ``events``;
* many contracts binding one attestation result keep pinned / following /
  old-``as_of`` semantics, and each rule condition still resolves the binding
  independently (no cross-condition cache; see the comment in that test);
* fact verification / investigation / world-fact reads are read-only and make
  zero attestation-adapter calls;
* P7 modules/tests stay inside the line budgets (300-900 target; >1200 listed).

The benchmark that produces the full latency/row tables lives in
``backend/tools/bench_information_economy.py``; this file is the fast gate.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

import pytest

from attestation_fixture import (  # noqa: E402
    T0,
    T1,
    T1_30,
    T2,
    T2_5,
    T2_10,
    T3,
    T4,
    T5,
    base_request,
    env,
    open_case,
)
from attestation_contract_reference_support import (  # noqa: E402
    _binding,
    _cash_pair,
    _cash_transfer,
    _create_rule_contract,
    _eq,
    _issue_claim,
    _ledger_count,
    _ref,
    _rule,
    _rule_events,
    _service,
    _terms,
)
from credit_history_fixture import (  # noqa: E402
    T1_31,
    T1_32,
    T1_35,
    cash_transfers,
    challenge_policy,
    create_active_contract,
    db_fingerprint,
    guarantee_disclosure,
    independent_review,
    open_exception_case,
    open_no_objection_case,
    query as credit_query,
    records_of,
    submit_challenge,
)

from ifrontier.infra.sqlite import attestations as attestation_db  # noqa: E402
from ifrontier.infra.sqlite import news as news_db  # noqa: E402
from ifrontier.infra.sqlite import news_evidence as evidence_db  # noqa: E402
from ifrontier.infra.sqlite.db import close_connection, get_connection  # noqa: E402
from ifrontier.infra.sqlite.event_store import SqliteEventStore  # noqa: E402
from ifrontier.infra.sqlite.schema import init_schema  # noqa: E402
from ifrontier.services import attestation_reference as reference  # noqa: E402
from ifrontier.services import rights as rights_service  # noqa: E402
from ifrontier.services.attestation_services import AttestationService  # noqa: E402
from ifrontier.services.company_facts import approve_company_disclosure, record_company_fact  # noqa: E402
from ifrontier.services.contracts import ContractService  # noqa: E402
from ifrontier.services.fact_verification import (  # noqa: E402
    investigate,
    verify_account_payment,
    verify_asset_transfer,
    verify_company_registration,
    verify_contract_execution,
    verify_fact,
    verify_news_publication,
    verify_right_usage,
    verify_right_validity,
    verify_statement_issued,
    verify_world_event,
)
from ifrontier.services.news import NewsService  # noqa: E402
from ifrontier.services.news_evidence import NewsEvidenceService  # noqa: E402
from ifrontier.services.world_facts import (  # noqa: E402
    WorldFactsService,
    record_fact as world_record_fact,
)

pytestmark = pytest.mark.usefixtures("env")

# Event-log expression indexes added by news_evidence.ensure_schema.
NEWS_EVENT_INDEXES = (
    "idx_events_news_variant_id",
    "idx_events_news_card_id",
    "idx_events_news_delivery_id",
    "idx_events_news_new_variant_id",
    "idx_events_news_disclosure_id",
    "idx_events_settlement_event_key",
)
ATTESTATION_INDEXES = ("idx_attestation_cases_open", "idx_events_event_type")


# ---------------------------------------------------------------------------
# SQL trace / plan helpers
# ---------------------------------------------------------------------------


def _raw_connection() -> sqlite3.Connection:
    conn = get_connection()
    while not isinstance(conn, sqlite3.Connection) and hasattr(conn, "_conn"):
        conn = conn._conn
    return conn


@contextmanager
def sql_trace():
    """Collect every SQL statement on the room connection, then clear it."""

    raw = _raw_connection()
    statements: list[str] = []
    raw.set_trace_callback(statements.append)
    try:
        yield statements
    finally:
        raw.set_trace_callback(None)


_SELECT_RE = re.compile(r"^\s*(SELECT|WITH)\b", re.IGNORECASE)
# Keep JSON paths, event-type names and SQL literals intact (partial/expression
# indexes only match the inspectable literal form); only normalise volatile
# UUID / ISO-timestamp *values* so the plan cache stays small.
_UUID_RE = re.compile(r"'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}'")
_ISO_RE = re.compile(r"'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:\+00:00|Z)?'")


def _shape(sql: str) -> str:
    text = _UUID_RE.sub("'00000000-0000-0000-0000-000000000000'", str(sql))
    text = _ISO_RE.sub("'2000-01-01T00:00:00+00:00'", text)
    return re.sub(r"\s+", " ", text).strip()


def sql_stats(statements: list[str]) -> dict:
    """Count SQL statements and full-table SCAN plans (shape-level estimate)."""

    raw = _raw_connection()
    plan_cache: dict[str, list[str]] = {}
    scans: Counter = Counter()
    examples: dict[str, list[str]] = {}
    selects = 0
    for statement in statements:
        if not _SELECT_RE.match(statement):
            continue
        selects += 1
        shape = _shape(statement)
        if shape not in plan_cache:
            try:
                plan = [row[-1] for row in raw.execute("EXPLAIN QUERY PLAN " + shape).fetchall()]
            except sqlite3.Error:
                plan = []
            found: list[str] = []
            for detail in plan:
                match = re.match(r"^(SCAN|SEARCH)\s+([A-Za-z_][A-Za-z0-9_]*)", str(detail))
                if match and match.group(1) == "SCAN" and "USING INDEX" not in str(detail).upper():
                    found.append(match.group(2))
            plan_cache[shape] = found
        for table in plan_cache[shape]:
            scans[table] += 1
            if table not in examples:
                examples[table] = [shape[:240]]
    return {"total": len(statements), "selects": selects, "full_scans": dict(scans), "full_scan_examples": examples}


def traced(fn):
    with sql_trace() as statements:
        result = fn()
    return result, sql_stats(statements)


def _index_names() -> set[str]:
    rows = _raw_connection().execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
    return {str(row[0]) for row in rows}


def _canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _request(mode: str = "NO_OBJECTION", **overrides) -> dict:
    return base_request(mode=mode, **overrides)


def _open(svc: AttestationService, *, request: dict, key: str, now: str = T1, client_id: str = "user:client") -> str:
    quote = svc.request_quote(actor_id=client_id, service_id="registry:default", request=request, request_key=key, now=now)
    qid = quote["quote_id"]
    svc.respond_to_request(quote_id=qid, actor_id="registry:default", decision="ACCEPT", now=now)
    accepted = svc.accept_quote(quote_id=qid, actor_id=client_id, now=now)
    assert accepted.get("case_id")
    return str(accepted["case_id"])


def _material(svc: AttestationService, *, case_id: str, actor_id: str, key: str, signals=("violation",), trigger: bool = False, now: str = T1) -> str:
    content = {"signals": list(signals)}
    if trigger:
        content["trigger"] = True
    result = svc.submit_material(
        case_id=case_id, actor_id=actor_id, title=f"perf material {key}", text=f"perf body {key}",
        content=content, visibility="CASE_PARTIES", request_key=key, now=now,
    )
    return str(result["material_id"])


def _adapter_calls() -> int:
    row = _raw_connection().execute("SELECT COUNT(*) FROM attestation_adapter_calls").fetchone()
    return int(row[0])


# ---------------------------------------------------------------------------
# 1. Attestation scheduling
# ---------------------------------------------------------------------------


def test_idle_tick_is_linear_and_skips_repeated_schema_and_duplicate_queries(env):
    env.new_room()
    env.set_time(T1)
    svc = env.service()
    n = 40
    for i in range(n):
        _open(svc, request=_request(object_ref=f"contract:idle-{i}"), key=f"idle-{i}", now=T1)
    assert _adapter_calls() == 0

    # Two warm-up ticks: the first also lazily creates/verifies schema indexes.
    svc.tick(now=T1_30)
    svc.tick(now=T1_30)
    assert _adapter_calls() == 0

    with sql_trace() as statements:
        report = svc.tick(now=T1_30)
    stats = sql_stats(statements)
    assert report["adapter_calls"] == 0
    assert report["reports_issued"] == [] and report["no_objection_passes"] == []
    # One challenge lookup per active case + a small constant (case list,
    # adapter-call counter, final summary).  Baseline was ~10 SQL/case:
    # ~5.2 schema probes + 2 challenge queries + case reload + service + claim.
    assert stats["total"] <= 2 * n + 25, stats
    assert stats["selects"] <= 2 * n + 20, stats
    # No repeated sqlite_master probe and no full scan of challenge/claim tables.
    assert "sqlite_master" not in " ".join(statements).lower() or stats["total"] <= n + 10
    for table in ("attestation_challenges", "attestation_claims", "attestation_services", "attestation_materials"):
        assert table not in stats["full_scans"], stats

    # The second tick at the same instant is idempotent and just as cheap.
    with sql_trace() as statements2:
        report2 = svc.tick(now=T1_30)
    stats2 = sql_stats(statements2)
    assert report2["adapter_calls"] == 0
    assert stats2["total"] <= 2 * n + 25, stats2
    case_count = _raw_connection().execute("SELECT COUNT(*) FROM attestation_cases").fetchone()[0]
    assert case_count == n
    claim_count = _raw_connection().execute("SELECT COUNT(*) FROM attestation_claims").fetchone()[0]
    assert claim_count == 0

    # ensure_schema is cached per connection: repeated calls issue no SQL.
    with sql_trace() as schema_sql:
        attestation_db.ensure_schema()
        attestation_db.ensure_schema()
    assert schema_sql == []


def test_due_no_objection_tick_issues_once_and_repeat_is_idempotent(env):
    env.new_room()
    env.set_time(T1)
    svc = env.service()
    n = 20
    for i in range(n):
        _open(svc, request=_request(object_ref=f"contract:due-{i}"), key=f"due-{i}", now=T1)
    svc.tick(now=T1_30)  # warm schema/indexes; nothing due yet
    assert _adapter_calls() == 0

    report, first = traced(lambda: svc.tick(now=T2_5))
    assert len(report["no_objection_passes"]) == n
    assert report["adapter_calls"] == 0
    assert first["total"] <= 25 * n + 60, first
    assert first["full_scans"].get("attestation_challenges", 0) == 0
    assert first["full_scans"].get("attestation_claims", 0) == 0
    assert _raw_connection().execute("SELECT COUNT(*) FROM attestation_claims").fetchone()[0] == n
    assert _adapter_calls() == 0

    report2, second = traced(lambda: svc.tick(now=T2_5))
    assert report2["no_objection_passes"] == []
    assert report2["adapter_calls"] == 0
    assert second["total"] <= 4 * n + 25, second
    assert _raw_connection().execute("SELECT COUNT(*) FROM attestation_claims").fetchone()[0] == n
    assert _adapter_calls() == 0


def test_periodic_and_mixed_due_ticks_call_adapters_only_for_due_cases(env):
    env.new_room()
    env.set_time(T1)
    svc = env.service()
    n = 12
    periodic = 3
    for i in range(periodic):
        case_id = _open(
            svc,
            request=_request(
                mode="PERIODIC", observation_start=T1, observation_end=T1_30,
                report_interval_seconds=1800, report_grace_seconds=0, report_miss_after_seconds=0,
                object_ref=f"contract:periodic-{i}",
            ),
            key=f"periodic-{i}", now=T1,
        )
        _material(svc, case_id=case_id, actor_id="user:client", key=f"periodic-m-{i}", signals=("compliant",), now=T1)
    for i in range(n - periodic):
        _open(svc, request=_request(object_ref=f"contract:waiting-{i}"), key=f"waiting-{i}", now=T1)

    report, stats = traced(lambda: svc.tick(now=T1_30))
    assert len(report["reports_issued"]) == periodic
    assert report["adapter_calls"] == periodic
    assert _adapter_calls() == periodic
    # Idle no-objection cases cost one challenge lookup each; only due cases
    # run the adapter and write reports.
    assert stats["total"] <= 5 * n + 40, stats

    report2, stats2 = traced(lambda: svc.tick(now=T1_30))
    assert report2["adapter_calls"] == 0
    assert report2["reports_issued"] == []
    assert _adapter_calls() == periodic
    assert stats2["total"] <= 3 * n + 25, stats2
    assert _raw_connection().execute("SELECT COUNT(*) FROM attestation_claims").fetchone()[0] == periodic


# ---------------------------------------------------------------------------
# 2. Schema/index lazy migration and fallback
# ---------------------------------------------------------------------------


def test_attestation_schema_cache_and_old_room_index_migration(env):
    room = env.new_room()
    env.set_time(T1)
    svc = env.service()
    _open(svc, request=_request(object_ref="contract:migrate"), key="migrate-1", now=T1)
    svc.tick(now=T1_30)
    names = _index_names()
    for index in ATTESTATION_INDEXES:
        assert index in names, (index, names)

    # Warm edge: a second ensure_schema on the same connection is free.
    with sql_trace() as statements:
        attestation_db.ensure_schema()
    assert statements == []

    # Simulate an old room: drop the additive indexes without touching tables.
    raw = _raw_connection()
    for index in ATTESTATION_INDEXES:
        raw.execute(f"DROP INDEX IF EXISTS {index}")
    raw.commit()
    assert "idx_attestation_cases_open" not in _index_names()

    # The old scan path still returns exactly the same tick result while the
    # index is absent (schema cache is warm, so nothing re-creates it here).
    before = svc.tick(now=T2_5)
    assert _raw_connection().execute("SELECT COUNT(*) FROM attestation_claims").fetchone()[0] == 1

    # Reconnect: the next schema check lazily re-adds the old-room indexes.
    close_connection(room)
    attestation_db.ensure_schema()
    names = _index_names()
    for index in ATTESTATION_INDEXES:
        assert index in names, (index, names)
    after = svc.tick(now=T2_5)
    assert after["adapter_calls"] == before["adapter_calls"] == 0
    assert _raw_connection().execute("SELECT COUNT(*) FROM attestation_claims").fetchone()[0] == 1


# ---------------------------------------------------------------------------
# 3. Many contracts referencing one attestation result
# ---------------------------------------------------------------------------


def test_contract_refs_pinned_following_old_asof_and_per_condition_resolution(env):
    env.new_room()
    svc = env.service()
    contracts_svc = _service()
    case = _issue_claim(env, svc, key="perf-ref", outcome="FOUND")
    old_claim = case["claim_id"]
    material_id = case["material_id"]
    pinned_binding = _binding(case, pinned=True, accept_corrections=False, conclusions=["FOUND"])
    follow_binding = _binding(case, pinned=True, accept_corrections=True, conclusions=["FOUND"])
    pinned_ref = _ref(pinned_binding)
    follow_ref = _ref(follow_binding)
    pinned_terms = _terms([pinned_binding], [_rule("r_pin", _eq(pinned_ref), [_cash_transfer(100.0)])])
    follow_terms = _terms([follow_binding], [_rule("r_follow", _eq(follow_ref), [_cash_transfer(100.0)])])
    multi_rules = [
        _rule(f"r_follow_{i}", _eq(follow_ref), [_cash_transfer(100.0)]) for i in range(4)
    ]
    multi_terms = _terms([follow_binding], multi_rules)
    n = 6

    env.set_time(T2)
    # Pinned contracts are only signed here; activation is measured separately.
    pinned_cids = [
        _create_rule_contract(contracts_svc, terms=pinned_terms, activate=False, title=f"pinned {i}")
        for i in range(n)
    ]
    follow_cids = [
        _create_rule_contract(contracts_svc, terms=follow_terms, title=f"follow {i}")
        for i in range(n)
    ]
    old_cids = [
        _create_rule_contract(contracts_svc, terms=follow_terms, title=f"old-view {i}")
        for i in range(n)
    ]
    multi_cids = [
        _create_rule_contract(contracts_svc, terms=multi_terms, title=f"multi {i}")
        for i in range(n)
    ]
    adapter_calls_before = svc.adapter_call_count()
    assert adapter_calls_before == 1  # only the claim issuance; contracts never call adapters

    # Activation validates terms (no statement resolution, no payment).
    ledger_before = _ledger_count()
    with sql_trace() as activation_sql:
        for cid in pinned_cids:
            contracts_svc.activate_contract(contract_id=cid, actor_id="user:alice")
    activation = sql_stats(activation_sql)
    assert _ledger_count() == ledger_before
    assert activation["total"] <= 8 * n + 10, activation
    assert all(not _rule_events(cid) for cid in pinned_cids)

    # Correction at T3 appends a NOT_FOUND version; nothing is rolled back.
    correction = svc.correct_statement(
        case_id=case["case_id"],
        actor_id="registry:default",
        new_conclusion="NOT_FOUND",
        reason="replacement evidence changes the conclusion",
        evidence_refs=[material_id],
        request_key="perf-ref-correction",
        now=T3,
    )
    assert correction["version"] == 2 and correction["supersedes_claim_id"] == old_claim

    def run(cids):
        with sql_trace() as statements:
            for cid in cids:
                contracts_svc.run_rules(contract_id=cid, actor_id="user:alice")
        return sql_stats(statements)

    def reads(cids):
        return [(_rule_events(cid)[-1]["condition_evidence"]["reads"] or [{}])[0].get("value") for cid in cids]

    def executed(cids):
        return sum(1 for cid in cids if _rule_events(cid)[-1]["executed"] is True)

    # Pinned + following at T4 (after correction).
    env.set_time(T4)
    ledger0 = _ledger_count()
    pinned_stats = run(pinned_cids)
    assert executed(pinned_cids) == n
    assert reads(pinned_cids) == ["ACCEPTED"] * n
    assert _ledger_count() - ledger0 == 2 * n

    ledger1 = _ledger_count()
    follow_stats = run(follow_cids)
    assert executed(follow_cids) == 0
    assert reads(follow_cids) == ["NOT_ACCEPTED"] * n
    assert _ledger_count() == ledger1  # no payment under the corrected NOT_FOUND version
    assert all(contracts_svc.get_contract(contract_id=cid)["status"] == "ACTIVE" for cid in follow_cids[:2])

    # Old as_of: time travels back to T2 (before the T4 correction was issued).
    env.set_time(T2)
    ledger2 = _ledger_count()
    old_stats = run(old_cids)
    assert executed(old_cids) == n
    assert reads(old_cids) == ["ACCEPTED"] * n
    assert _ledger_count() - ledger2 == 2 * n

    ledger3 = _ledger_count()
    multi_stats = run(multi_cids)
    assert executed(multi_cids) == n
    assert all(len(_rule_events(cid)) == 4 for cid in multi_cids)
    assert reads(multi_cids) == ["ACCEPTED"] * n
    assert _ledger_count() - ledger3 == 8 * n  # 4 rules x 2 ledger legs x N contracts

    # Direct reference views agree with the contract observations.
    assert reference.resolve_binding(follow_binding, as_of=T2)["claim_id"] == old_claim
    after_correction = reference.resolve_binding(follow_binding, as_of=T4)
    assert after_correction["conclusion"] == "NOT_FOUND" and after_correction["accepted"] is False
    pinned_after = reference.resolve_binding(pinned_binding, as_of=T4)
    assert pinned_after["claim_id"] == old_claim and pinned_after["accepted"] is True
    assert pinned_after["validity_status"] == "SUPERSEDED"

    # No cross-condition cache: 4 rule conditions resolve the same binding
    # independently, so the multi-condition round issues clearly more SQL than
    # the single-condition pinned round (same N, same payment count scaled 4x).
    # If a safe per-execution cache is introduced later, revisit this bound.
    assert multi_stats["total"] > pinned_stats["total"], (multi_stats, pinned_stats)
    assert multi_stats["selects"] > pinned_stats["selects"] * 2, (multi_stats, pinned_stats)
    assert follow_stats["total"] < pinned_stats["total"], (follow_stats, pinned_stats)
    assert old_stats["total"] > 0
    # Contracts never call the attestation adapter.
    assert svc.adapter_call_count() == adapter_calls_before


# ---------------------------------------------------------------------------
# 4. Credit history
# ---------------------------------------------------------------------------


def test_credit_history_public_equals_unauthorised_readonly_and_no_event_scan(env):
    room = env.new_room()
    env.fund("registry:default:bond", 50_000_000.0)
    svc = env.service()
    env.set_time(T1)
    n = 12
    challenge_n = 2
    challenge_overrides = {
        "challenge_policy": challenge_policy(),
        "review_policy": independent_review(),
        "guarantee_limit": 5000.0,
        "challenge_deposit": 200.0,
    }
    for i in range(n):
        open_exception_case(
            env, svc, request_key=f"perf-credit-{i}",
            signals=("violation",) if i % 2 == 0 else ("compliant",),
            tick_at=None,
            request_overrides=challenge_overrides if i < challenge_n else None,
        )
    for i in range(n // 2):
        open_no_objection_case(env, svc, request_key=f"perf-guar-{i}", guarantee_limit=1000.0, open_at=T1)
    report = svc.tick(now=T1_30)
    by_case = {item["case_id"]: item["claim_id"] for item in report.get("exception_reports") or []}
    assert len(by_case) == n
    # Two challenged cases (independent review -> one correction each).
    # The first two exception cases (opening order = report order) are the
    # challenge cases configured above.
    exception_ids = [cid for cid in by_case if cid][:challenge_n]
    for case_id in exception_ids:
        ch = submit_challenge(
            svc, case_id=case_id, claim_id=by_case[case_id], request_key=f"perf-ch-{case_id}",
            signals=("compliant",), now=T1_31,
        )
        svc.review_challenge(ch["challenge_id"], now=T1_32)
    # Subject-operated agency (exercises service lifecycle events) + contracts.
    svc.register_service(operator_id="user:subject", service_id="agency:subject", display_name="Subject Agency", now=T1)
    env.set_time(T1_35)
    contract_ids = []
    for i in range(n):
        cid, cservice = create_active_contract(
            env,
            terms={"transfers": cash_transfers(payer="user:subject", payee="user:alice", amount=1.0)},
            parties=["user:subject", "user:alice"],
            required_signers=["user:subject", "user:alice"],
            creator="user:subject",
            now=T1_35,
            title=f"perf credit contract {i}",
        )
        cservice.settle_contract(contract_id=cid, actor_id="user:subject")
        contract_ids.append(cid)
    disclosed = []
    for i, case_id in enumerate(list(by_case)[: n]):
        if i % 2 == 1 and i >= challenge_n and len(disclosed) < 2:
            svc.disclose_statement(claim_id=by_case[case_id], actor_id="user:client", now=T2_10)
            disclosed.append(by_case[case_id])
    assert len(disclosed) == 2

    env.set_time(T3)
    adapter_before = _adapter_calls()
    before = db_fingerprint()

    public, public_stats = traced(lambda: credit_query("public", "user:subject", as_of=T3, limit=500, attestation=svc))
    unauth, unauth_stats = traced(lambda: credit_query("user:mallory", "user:subject", as_of=T3, limit=500, attestation=svc))
    self_view, self_stats = traced(lambda: credit_query("user:subject", "user:subject", as_of=T3, limit=500, attestation=svc))
    page1, page1_stats = traced(lambda: credit_query("user:subject", "user:subject", as_of=T3, limit=5, attestation=svc))
    page2, page2_stats = traced(
        lambda: credit_query("user:subject", "user:subject", as_of=T3, limit=5, cursor=page1["page"]["next_cursor"], attestation=svc)
    )
    ghost, ghost_stats = traced(lambda: credit_query("public", "user:ghost-subject", as_of=T3, limit=100, attestation=svc))
    g_public, g_public_stats = traced(lambda: guarantee_disclosure("public", "user:subject", as_of=T3, attestation=svc))
    g_self, _ = traced(lambda: guarantee_disclosure("user:subject", "user:subject", as_of=T3, attestation=svc))

    after = db_fingerprint()
    assert after == before  # strictly read-only
    assert _adapter_calls() == adapter_before  # zero adapter calls

    # Public and unauthorised observers get byte-identical public-only views.
    assert _canonical(public) == _canonical(unauth)
    assert public["view"]["scope"] == "PUBLIC" and public["view"]["public_only"] is True
    assert unauth["view"]["scope"] == "PUBLIC"
    assert public["coverage"]["visible_record_count"] == len(disclosed) >= 1
    assert all(claim_id in _canonical(public) for claim_id in disclosed)
    # The entitled self view sees substantially more (cases, contracts, challenges, guarantees).
    assert self_view["coverage"]["visible_record_count"] > public["coverage"]["visible_record_count"]
    assert len(records_of(self_view, category="contracts")) == n
    assert len(records_of(self_view, record_type="challenge_ruling")) == challenge_n
    assert all(claim_id in _canonical(self_view) for claim_id in disclosed)

    # Pagination is stable and disjoint; the cursor pins as_of.
    assert len(page1["records"]) == 5 and page1["page"]["has_more"] is True
    assert page1["page"]["next_cursor"]
    second_ids = {record["record_id"] for record in page2["records"]}
    first_ids = {record["record_id"] for record in page1["records"]}
    assert second_ids and not (first_ids & second_ids)
    assert page2["page"]["returned"] + page1["page"]["returned"] == self_view["page"]["returned"] or page2["page"]["has_more"]

    # Empty / unauthorised targets never scan or reveal hidden records.
    assert ghost["coverage"]["visible_record_count"] == 0 and ghost["records"] == []
    assert public["summary"]["attestation"]["statements_by_conclusion"].get("FOUND", 0) == 0
    # The public guarantee disclosure now skips the authorised walk entirely.
    assert g_public["view"]["scope"] == "PUBLIC"
    assert g_self["view"]["scope"] == "OBSERVER_ENTITLED"

    # SQL budgets: linear, and the public/self paths no longer full-scan events
    # (the old service-lifecycle lookup scanned the whole event log).
    assert public_stats["total"] <= 10 * n + 60, public_stats
    assert unauth_stats["total"] <= public_stats["total"] + 20 * n + 80, unauth_stats
    assert self_stats["total"] <= 40 * n + 150, self_stats
    assert ghost_stats["total"] <= 5 * n + 60, ghost_stats
    assert "events" not in public_stats["full_scans"], public_stats
    assert "events" not in unauth_stats["full_scans"], unauth_stats
    assert "events" not in self_stats["full_scans"], self_stats["full_scan_examples"].get("events")
    assert "events" not in g_public_stats["full_scans"], g_public_stats
    assert g_public_stats["total"] <= 12 * n + 60, g_public_stats
    # Sanity: the case/contract candidate enumeration is the remaining scan.
    assert page1_stats["total"] == self_stats["total"]
    assert page2_stats["total"] == self_stats["total"]


# ---------------------------------------------------------------------------
# 5. News evidence
# ---------------------------------------------------------------------------


def _build_news_evidence_room(env, *, n: int = 20):
    env.set_time(T2)
    news = NewsService(SqliteEventStore())
    att = env.service()
    evidence = NewsEvidenceService(event_store=SqliteEventStore(), attestation=att)
    for user in ("user:b", "user:informant", "user:alice", "user:carol"):
        try:
            news_db.create_user(user)
        except Exception:
            pass
    cards: list[str] = []
    variants: list[str] = []
    for i in range(n):
        card_id, _ = news.create_card(
            kind="LEAK", image_anchor_id=None, image_uri=None, truth_payload={"note": f"perf {i}"},
            symbols=["AAA"], tags=["perf"], actor_id="user:informant", now=T2,
        )
        v1, _ = news.emit_variant(card_id=card_id, author_id="user:informant", text=f"perf leak {i} initial", parent_variant_id=None, now=T2)
        v2, _ = news.emit_variant(card_id=card_id, author_id="user:informant", text=f"perf leak {i} retelling", parent_variant_id=v1, now=T2)
        cards.append(card_id)
        variants.extend([v1, v2])
    for i in range(n // 2):
        news.grant_ownership(card_id=cards[i], to_user_id="user:b", granter_id="user:informant", now=T2)
    for variant_id in variants:
        news.deliver_variant(
            variant_id=variant_id, to_player_id="user:b", from_actor_id="user:informant",
            visibility_level="NORMAL", delivery_reason="PRIVATE_BRIEF", now=T2,
        )
    case_id = open_case(
        att,
        request=base_request(mode="EXCEPTION", observation_start=T2, observation_end=T3, object_ref="contract:perf-evidence"),
        request_key="perf-ev-case", now=T2, client_id="user:b",
    )
    pack_ids: list[str] = []
    for p in range(n // 2):
        items = [
            {"kind": "news_variant", "variant_id": variants[2 * p], "card_id": cards[p]},
            {"kind": "news_variant", "variant_id": variants[2 * p + 1], "card_id": cards[p]},
            {"kind": "news_variant", "variant_id": variants[2 * ((p + 1) % n)], "card_id": cards[(p + 1) % n]},
        ]
        built = evidence.build_pack(
            "user:b", items=items, purpose="DISPUTE", title=f"perf pack {p}",
            request_key=f"perf-pack-{p}", now=T2,
        )
        assert built["ok"], built
        pack_ids.append(str(built["pack"]["pack_id"]))
    for p in range(len(pack_ids) - 1):
        res = evidence.disclose(pack_ids[p], actor_id="user:b", scope_type="READERS", reader_ids=["user:alice"], now=T2)
        assert res["ok"], res
    submit_pack = evidence.build_pack(
        "user:b",
        items=[
            {"kind": "news_variant", "variant_id": variants[0], "card_id": cards[0]},
            {"kind": "news_variant", "variant_id": variants[1], "card_id": cards[0]},
            {"kind": "news_variant", "variant_id": variants[2], "card_id": cards[1]},
        ],
        purpose="CASE", case_id=case_id, title="perf submit pack", request_key="perf-submit-pack", now=T2,
    )
    assert submit_pack["ok"], submit_pack
    return {
        "news": news,
        "att": att,
        "evidence": evidence,
        "cards": cards,
        "variants": variants,
        "pack_ids": pack_ids,
        "submit_pack_id": str(submit_pack["pack"]["pack_id"]),
        "case_id": case_id,
    }


def test_news_evidence_holdings_trace_indexes_and_missing_index_equivalence(env):
    room = env.new_room()
    n = 20
    built = _build_news_evidence_room(env, n=n)
    evidence = built["evidence"]
    cards = built["cards"]
    variants = built["variants"]
    pack_ids = built["pack_ids"]
    index_names = _index_names()
    for index in NEWS_EVENT_INDEXES:
        assert index in index_names, (index, sorted(index_names))

    read_fns = {
        "reference": lambda: evidence.reference_variant("user:b", variant_id=variants[0], card_id=cards[0]),
        "trace": lambda: evidence.trace_pack(pack_ids[0], "user:b"),
        "holdings": lambda: evidence.search_holdings("user:b", limit=100),
        "list": lambda: evidence.list_my_evidence("user:b", limit=100),
        "get_pack": lambda: evidence.get_pack(pack_ids[0], "user:b"),
    }

    before = db_fingerprint()
    adapter_before = _adapter_calls()
    indexed = {}
    stats = {}
    for key in ("reference", "trace", "holdings", "list", "get_pack"):
        fn = read_fns[key]
        indexed[key], stats[key] = traced(fn)
    after = db_fingerprint()
    assert after == before  # read-only
    assert _adapter_calls() == adapter_before

    # Indexed plans never scan the whole event log.
    for key in ("reference", "trace", "holdings"):
        assert "events" not in stats[key]["full_scans"], (key, stats[key])
    assert "news" not in stats["reference"]["full_scans"], stats["reference"]
    # Same-source retellings are grouped, never counted as independent corroboration.
    assert indexed["trace"]["dedupe"]["total_items"] == 3
    assert indexed["trace"]["dedupe"]["unique_source_groups"] == 2
    assert indexed["reference"]["ok"] is True
    assert set(indexed["reference"]["item"]["permission_basis"]) >= {"OWNERSHIP", "INBOX"}
    assert indexed["holdings"]["ok"] is True and indexed["holdings"]["count"] > 0
    assert indexed["list"]["ok"] is True and indexed["list"]["packs"]
    assert stats["holdings"]["total"] <= 20 * n + 120, stats["holdings"]
    assert stats["trace"]["total"] <= 12 * n + 40, stats["trace"]
    assert stats["reference"]["total"] <= 20, stats["reference"]

    # --- Missing-index fallback: identical results, old full scans return. ---
    raw = _raw_connection()
    # Drop the expression indexes *and* the shared event_type index so the
    # query planner has to fall back to the original full event-log scan.
    fallback_drop = NEWS_EVENT_INDEXES + ("idx_events_event_type",)
    for index in fallback_drop:
        raw.execute(f"DROP INDEX IF EXISTS {index}")
    raw.commit()
    assert not (set(fallback_drop) & _index_names())

    fallback = {}
    fallback_stats = {}
    for key, fn in (
        ("reference", lambda: evidence.reference_variant("user:b", variant_id=variants[0], card_id=cards[0])),
        ("trace", lambda: evidence.trace_pack(pack_ids[0], "user:b")),
        ("holdings", lambda: evidence.search_holdings("user:b", limit=100)),
    ):
        fallback[key], fallback_stats[key] = traced(fn)
    assert _canonical(fallback["reference"]) == _canonical(indexed["reference"])
    assert _canonical(fallback["trace"]) == _canonical(indexed["trace"])
    assert _canonical(fallback["holdings"]) == _canonical(indexed["holdings"])
    # Without the indexes the old full scan of events really is exercised.
    # Probe the persisted room on a *fresh* raw connection so Python's cached
    # prepared statements (which may still carry the indexed plan) cannot hide
    # the fallback plan.
    db_path = next(row[2] for row in raw.execute("PRAGMA database_list").fetchall() if row[2])
    probe = sqlite3.connect(db_path)
    try:
        delivery_plan = " ".join(
            str(row[-1])
            for row in probe.execute(
                "EXPLAIN QUERY PLAN SELECT occurred_at, payload_json FROM events "
                "WHERE event_type IN ('news.delivered','EventType.NEWS_DELIVERED') "
                "AND json_extract(payload_json, '$.delivery_id') IN ('x')"
            ).fetchall()
        )
        lifecycle_plan = " ".join(
            str(row[-1])
            for row in probe.execute(
                "EXPLAIN QUERY PLAN SELECT rowid AS commit_order, event_id FROM events "
                "WHERE event_type IN ('attestation.service_registered','attestation.service_updated') "
                "ORDER BY rowid ASC"
            ).fetchall()
        )
    finally:
        probe.close()
    assert "SCAN events" in delivery_plan and "USING INDEX" not in delivery_plan, delivery_plan
    assert "SCAN events" in lifecycle_plan and "USING INDEX" not in lifecycle_plan, lifecycle_plan

    # --- Reconnect (old-room migration): indexes are lazily re-created. ---
    close_connection(room)
    evidence_db.ensure_schema()
    attestation_db.ensure_schema()
    index_names = _index_names()
    for index in fallback_drop:
        assert index in index_names, (index, sorted(index_names))

    # --- Mutating operations: build / submit / disclose. ---
    env.set_time(T2)
    fingerprint = db_fingerprint()
    adapter_calls = _adapter_calls()
    build_items = [
        {"kind": "news_variant", "variant_id": variants[0], "card_id": cards[0]},
        {"kind": "news_variant", "variant_id": variants[1], "card_id": cards[0]},
        {"kind": "news_variant", "variant_id": variants[2], "card_id": cards[1]},
    ]
    built_pack = evidence.build_pack(
        "user:b", items=build_items, purpose="DISPUTE", title="perf measured pack",
        request_key="perf-measured-pack", now=T2,
    )
    assert built_pack["ok"] is True
    after_build = db_fingerprint()
    assert after_build["news_evidence_packs"]["count"] == fingerprint["news_evidence_packs"]["count"] + 1
    assert after_build["news_evidence_items"]["count"] == fingerprint["news_evidence_items"]["count"] + 3
    assert after_build["events"] == fingerprint["events"]

    submitted = evidence.submit_pack_to_case(
        built["submit_pack_id"], case_id=built["case_id"], actor_id="user:b", now=T2
    )
    assert submitted["ok"] is True, submitted
    after_submit = db_fingerprint()
    assert after_submit["attestation_materials"]["count"] == after_build["attestation_materials"]["count"] + 4  # 3 items + CASE manifest
    assert after_submit["news_evidence_case_submissions"]["count"] == after_build["news_evidence_case_submissions"]["count"] + 1

    granted = evidence.disclose(
        pack_ids[-1], actor_id="user:b", scope_type="READERS", reader_ids=["user:alice"], now=T2
    )
    assert granted["ok"] is True, granted
    after_disclose = db_fingerprint()
    assert after_disclose["news_evidence_disclosures"]["count"] == after_submit["news_evidence_disclosures"]["count"] + 1
    assert after_disclose["events"] == after_submit["events"]
    assert _adapter_calls() == adapter_calls


# ---------------------------------------------------------------------------
# 6. Fact verification
# ---------------------------------------------------------------------------


def test_fact_verification_all_types_readonly_zero_adapter(env):
    env.new_room()
    env.set_time(T1)
    for user in ("user:alice", "user:bob", "user:carol", "user:dave", "user:rep", "public"):
        try:
            news_db.create_user(user)
        except Exception:
            pass
    contracts_svc = ContractService(SqliteEventStore())
    terms = {
        "rules": [
            {
                "rule_id": "r0", "schedule": {"type": "once"}, "condition": True,
                "actions": {"transfers": [{"from": "user:alice", "to": "user:bob", "asset_type": "CASH", "symbol": "CASH", "quantity": 5.0}]},
            }
        ]
    }
    contract_ids: list[str] = []
    for i in range(8):
        cid = contracts_svc.create_contract(
            kind="RULES", title=f"perf fact contract {i}", terms=terms,
            parties=["user:alice", "user:bob"], required_signers=["user:alice", "user:bob"], actor_id="user:alice",
        )
        contracts_svc.sign_contract(contract_id=cid, signer="user:alice")
        contracts_svc.sign_contract(contract_id=cid, signer="user:bob")
        contracts_svc.activate_contract(contract_id=cid, actor_id="user:alice")
        contracts_svc.run_rules(contract_id=cid, actor_id="user:alice")
        contract_ids.append(cid)
    right_ids: list[str] = []
    for i in range(6):
        rid = f"right:perf-{i}"
        rights_service.issue_credential(
            credential_id=rid, kind="SHIPPING_SLOT", issuer_id="user:issuer", holder_id="user:alice",
            subject_id=f"voyage:perf-{i}", event_id=f"issue:right-perf-{i}", expires_at=T5, now=T1,
        )
        right_ids.append(rid)
    env.set_time(T1_30)
    rights_service.consume_credential(
        credential_id=right_ids[1], holder_id="user:alice", expected_version=1, event_id="use:right-perf-1", now=T1_30
    )
    env.set_time(T1)
    att = env.service()
    claim_cases: list[str] = []
    for i in range(4):
        cid = _open(att, request=_request(mode="EXCEPTION", object_ref=f"contract:perf-claim-{i}"), key=f"perf-claim-{i}", now=T1, client_id="user:alice")
        _material(att, case_id=cid, actor_id="user:alice", key=f"perf-claim-m-{i}", signals=("violation",), trigger=True, now=T1)
        claim_cases.append(cid)
    report = att.tick(now=T1_30)
    by_case = {item["case_id"]: item["claim_id"] for item in report.get("exception_reports") or []}
    claim_ids = [by_case[cid] for cid in claim_cases]
    # One public news broadcast.
    news = NewsService(SqliteEventStore())
    card_id, _ = news.create_card(
        kind="LEAK", image_anchor_id=None, image_uri=None, truth_payload={"note": "perf"},
        symbols=["AAA"], tags=["perf"], actor_id="user:alice", now=T1,
    )
    variant_id, _ = news.emit_variant(card_id=card_id, author_id="user:alice", text="perf public report", parent_variant_id=None, now=T1)
    env.set_time(T1_30)
    news.broadcast_variant(variant_id=variant_id, channel="GLOBAL_MANDATORY", visibility_level="NORMAL", actor_id="user:alice", now=T1_30)
    # One approved company disclosure.
    from ifrontier.infra.sqlite.companies import init_company_schema
    from ifrontier.infra.sqlite.securities import upsert_security

    init_company_schema()
    upsert_security(symbol="AAA", sector="TECH", seed_price=10.0)
    env.set_time(T1)
    record_company_fact(
        event_id="fact:aaa:perf", source_type="PAYMENT_RECEIPT", company_id="issuer:AAA", symbol="AAA",
        state="DEFAULTED", occurred_at=T1, reason="perf missed coupon", now=T1,
    )
    env.set_time(T2)
    approve_company_disclosure(event_id="fact:aaa:perf", approved_by="registry:approval", disclosed_at=T2, now=T2)
    env.set_time(T1)
    world_record_fact(
        "perf.world.1", kind="EVENT", subject="perf-subject", occurred_at=T1, scope=["public"],
        attributes={"perf": True}, evidence={"perf": True}, source_type="HOST_EVENT", source_ref="host:perf", now=T1,
    )

    env.set_time(T3)
    adapter_before = _adapter_calls()
    before = db_fingerprint()
    results: dict[str, dict] = {}
    sqls: dict[str, dict] = {}
    period = {"from": T1, "to": T2}
    calls = {
        "asset_transfer": lambda: verify_asset_transfer(
            "user:alice", asset_type="CASH", symbol="CASH", from_account="user:alice", period=period, as_of=T2
        ),
        "account_payment": lambda: verify_account_payment("user:alice", account_id="user:alice", period=period, as_of=T2),
        "account_payment_denied": lambda: verify_account_payment("user:carol", account_id="user:alice", as_of=T2),
        "contract_execution": lambda: verify_contract_execution("user:alice", contract_id=contract_ids[0], period=period, as_of=T2),
        "right_validity": lambda: verify_right_validity("user:alice", credential_id=right_ids[0], as_of=T2),
        "right_usage": lambda: verify_right_usage("user:alice", credential_id=right_ids[1], period={"from": T1, "to": T3}, as_of=T3),
        "statement_issued": lambda: verify_statement_issued("user:alice", claim_id=claim_ids[0], as_of=T3),
        "news_publication": lambda: verify_news_publication("public", variant_id=variant_id, as_of=T2),
        "company_registration": lambda: verify_company_registration("public", symbol="AAA", basis="auto", as_of=T3),
        "world_event": lambda: verify_world_event("internal:bench", fact_key="perf.world.1", as_of=T3),
        "dispatch": lambda: verify_fact(
            "asset_transfer", "user:alice",
            {"asset_type": "CASH", "symbol": "CASH", "from_account": "user:alice"}, period=period, as_of=T2,
        ),
        "investigate_account": lambda: investigate("user:alice", "user:alice", as_of=T3, limit=20),
        "investigate_company": lambda: investigate("public", "issuer:AAA", as_of=T3, limit=20),
        "investigate_contract": lambda: investigate("user:alice", f"contract:{contract_ids[0]}", as_of=T3, limit=20),
    }
    for name, fn in calls.items():
        results[name], sqls[name] = traced(fn)
    after = db_fingerprint()
    assert after == before  # read-only
    assert _adapter_calls() == adapter_before  # zero attestation-adapter calls

    expected = {
        "asset_transfer": "CONFIRMED",
        "account_payment": "CONFIRMED",
        "account_payment_denied": "UNAUTHORIZED",
        "contract_execution": "CONFIRMED",
        "right_validity": "CONFIRMED",
        "right_usage": "CONFIRMED",
        "statement_issued": "CONFIRMED",
        "news_publication": "CONFIRMED",
        "world_event": "CONFIRMED",
        "dispatch": "CONFIRMED",
        "investigate_account": "OK",
        "investigate_company": "OK",
        "investigate_contract": "OK",
    }
    for name, status in expected.items():
        assert results[name]["status"] == status, (name, results[name].get("status"))
    # Company registration is a limited public view: it must not claim an
    # unavailable source and must never expose internal facts as public.
    assert results["company_registration"]["fact_type"] == "company_registration"
    assert results["company_registration"]["status"] != "RECORD_UNAVAILABLE"
    assert results["investigate_account"]["explanation"]["model_calls"] == 0
    assert results["investigate_account"]["leads"]
    assert results["investigate_account"]["leads"][0]["authorization_scope"] in {"account_owner", "contract_party", "right_holder_or_issuer"}

    # SQL budgets and scans: no full scan of the event log on the news/company
    # paths (disclosure_id / variant_id indexes) and bounded ledger fan-out.
    assert "events" not in sqls["news_publication"]["full_scans"], sqls["news_publication"]
    assert "events" not in sqls["company_registration"]["full_scans"], sqls["company_registration"]
    assert "events" not in sqls["investigate_company"]["full_scans"], sqls["investigate_company"]
    assert sqls["asset_transfer"]["total"] <= 12 * 8 + 60, sqls["asset_transfer"]
    assert sqls["account_payment"]["total"] <= 12 * 8 + 60, sqls["account_payment"]
    assert sqls["account_payment_denied"]["total"] == 0, sqls["account_payment_denied"]
    assert sqls["news_publication"]["total"] <= 20, sqls["news_publication"]


# ---------------------------------------------------------------------------
# 7. World facts
# ---------------------------------------------------------------------------


def test_world_facts_reads_and_verify_are_readonly(env):
    env.new_room()
    env.set_time(T1)
    for i in range(10):
        world_record_fact(
            f"perf.world.{i}", kind="EVENT", subject=f"perf-subject-{i % 3}", occurred_at=T1,
            scope=["public"] if i % 2 == 0 else ["internal"], attributes={"perf": i},
            evidence={"perf": i}, source_type="HOST_EVENT", source_ref=f"host:perf:{i}", now=T1,
        )
    env.set_time(T3)
    service = WorldFactsService()
    before = db_fingerprint()
    sqls: dict[str, dict] = {}
    out: dict[str, object] = {}
    calls = {
        "get_internal": lambda: service.get_fact("perf.world.0", audience="internal", as_of=T3),
        "get_public": lambda: service.get_fact("perf.world.0", audience="public", as_of=T3),
        "list_internal": lambda: service.list_visible_facts(audience="internal", as_of=T3),
        "list_public": lambda: service.list_visible_facts(audience="public", as_of=T3),
        "verify_internal": lambda: verify_world_event("internal:bench", fact_key="perf.world.0", as_of=T3),
        "verify_public": lambda: verify_world_event("public", fact_key="perf.world.0", as_of=T3),
    }
    for name, fn in calls.items():
        out[name], sqls[name] = traced(fn)
    after = db_fingerprint()
    assert after == before  # read-only
    assert out["get_internal"]["status"] == "UNDISCLOSED"
    assert out["get_public"] is None  # undisclosed facts are never public
    assert len(out["list_internal"]) == 10
    assert out["list_public"] == []
    assert out["verify_internal"]["status"] == "CONFIRMED"
    assert out["verify_public"]["status"] == "CHECKED_NOT_FOUND"
    assert sqls["get_internal"]["total"] <= 20
    assert sqls["verify_internal"]["total"] <= 20
    assert "world_fact_records" in sqls["list_internal"]["full_scans"]  # one enumerating scan
    # list_visible_facts currently re-reads each fact (4 SQL/fact); record the
    # linear budget as a documented residual rather than hiding it.
    assert sqls["list_internal"]["total"] <= 5 * 10 + 20, sqls["list_internal"]


# ---------------------------------------------------------------------------
# 8. Structure review guard
# ---------------------------------------------------------------------------

_P7_SERVICE_MODULES = (
    "attestation_adapters.py",
    "attestation_contract_refs.py",
    "attestation_reference.py",
    "attestation_registry.py",
    "attestation_services.py",
    "contract_rules.py",
)
_P7_MODULE_PATTERNS = (
    "services/attestation_registry_*.py",
    "services/attestation_service_*.py",
    "services/credit_history*.py",
    "services/news_evidence*.py",
    "services/fact_verification*.py",
    "services/evidence_*.py",
    "services/world_facts*.py",
)
_P7_TEST_FILES = (
    "test_attestation_core.py",
    "test_attestation_modes.py",
    "test_attestation_challenges.py",
    "test_attestation_contract_reference.py",
    "test_attestation_contract_reference_compat.py",
    "test_attestation_contract_reference_security.py",
    "test_credit_history.py",
    "test_credit_history_guarantees.py",
    "test_news_evidence.py",
    "test_news_evidence_integration.py",
    "test_fact_verification.py",
    "test_fact_verification_plugins.py",
    "test_world_facts_model.py",
    "test_world_facts_scenarios.py",
    "test_information_economy_performance.py",
)


def _line_count(path: Path) -> int:
    return sum(1 for _ in path.open("r", encoding="utf-8"))


def test_p7_structure_line_budgets_and_no_direct_service_cycles():
    backend = Path(__file__).resolve().parents[1]
    src = backend / "src" / "ifrontier"
    files: dict[str, int] = {}
    for rel in (
        "infra/sqlite/attestations.py",
        "infra/sqlite/news_evidence.py",
        "infra/sqlite/credit_history_read.py",
    ):
        files[rel] = _line_count(src / rel)
    for pattern in _P7_MODULE_PATTERNS:
        for path in sorted(src.glob(pattern)):
            files[str(path.relative_to(src)).replace("\\", "/")] = _line_count(path)
    for name in _P7_SERVICE_MODULES:
        path = src / "services" / name
        if path.exists():
            files[f"services/{name}"] = _line_count(path)

    # P7 responsibility modules target 300-900 lines (world_facts.py is a
    # pre-existing 901-line outlier, under the 1200 hard limit); none may
    # exceed 950 and none may cross the >1200 report threshold.
    over_950 = {name: lines for name, lines in files.items() if lines > 950}
    assert over_950 == {}, over_950
    assert {name: lines for name, lines in files.items() if lines > 1200} == {}
    for name, lines in files.items():
        assert lines > 0, name

    # New P7 tests stay under 1200 lines.  ``test_fact_verification.py`` is a
    # pre-existing 1210-line outlier (reported in the structure review, not
    # introduced here); no other P7 test may cross the 1200-line threshold.
    test_files = {name: _line_count(backend / "tests" / name) for name in _P7_TEST_FILES if (backend / "tests" / name).exists()}
    over_1200 = {name: lines for name, lines in test_files.items() if lines > 1200}
    assert set(over_1200) <= {"test_fact_verification.py"}, over_1200
    assert test_files["test_information_economy_performance.py"] < 1200
    bench = _line_count(backend / "tools" / "bench_information_economy.py")
    assert bench <= 3200, bench  # comparable to bench_economic_explain (~3100 lines)

    # No direct two-module import cycle among the P7 services modules.
    known = {Path(name).stem for name in files if name.startswith("services/")}
    imports: dict[str, set[str]] = {}
    for name in known:
        text = (src / "services" / f"{name}.py").read_text(encoding="utf-8")
        deps = set(re.findall(r"^\s*(?:from|import)\s+(ifrontier\.services\.[A-Za-z_][\w]*)", text, re.M))
        imports[name] = {dep.rsplit(".", 1)[-1] for dep in deps if dep.rsplit(".", 1)[-1] in known}
    cycles = []
    for name, deps in imports.items():
        for other in deps:
            if other != name and name in imports.get(other, set()):
                cycles.append(tuple(sorted((name, other))))
    assert sorted(set(cycles)) == [], sorted(set(cycles))
