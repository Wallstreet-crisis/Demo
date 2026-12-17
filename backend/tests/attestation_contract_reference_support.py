"""Shared helpers for the P3 restricted attestation-reference tests.

These tests use only isolated real SQLite rooms from ``attestation_fixture.env``
and the offline deterministic adapter; no network, online model or default room
database is touched.  Helpers are shared by the core, security and compatibility
test modules.
"""

from __future__ import annotations

import hashlib
import json

from attestation_fixture import T1, base_request, open_case

from ifrontier.infra.sqlite.db import get_connection
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.services import attestation_contract_refs as att_refs
from ifrontier.services import attestation_reference as reference
from ifrontier.services.contracts import ContractService


T1_30 = "2026-12-17T10:30:00+00:00"
T6 = "2026-12-17T15:00:00+00:00"
T7 = "2026-12-17T16:00:00+00:00"

PARTIES = ["user:alice", "user:bob"]  # both are contract parties; neither is a case reader
PROTOCOL = "attest-v1"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _service() -> ContractService:
    return ContractService(SqliteEventStore())


def _cash_transfer(quantity: float = 100.0, *, from_account: str = "user:alice", to_account: str = "user:bob"):
    return {
        "from": from_account,
        "to": to_account,
        "asset_type": "CASH",
        "symbol": "CASH",
        "quantity": quantity,
    }


def _rule(rule_id: str, condition, transfers, *, schedule=None):
    return {
        "rule_id": rule_id,
        "schedule": schedule or {"type": "once"},
        "condition": condition,
        "actions": {"transfers": list(transfers)},
    }


def _eq(ref: str, value: str = "ACCEPTED"):
    return {"op": "==", "left": {"var": ref}, "right": value}


def _ne(ref: str, value: str = "ACCEPTED"):
    return {"op": "!=", "left": {"var": ref}, "right": value}


def _ref(binding) -> str:
    return f"{att_refs.ATTESTATION_VAR_PREFIX}{reference.binding_digest(binding)}"


def _binding(
    case: dict,
    *,
    pinned: bool = True,
    accept_corrections: bool = False,
    conclusions=("FOUND",),
    kinds=None,
    **overrides,
):
    binding = {
        "case_id": case["case_id"],
        "observation_start": case["window_start"],
        "observation_end": case["window_end"],
        "protocol_version": PROTOCOL,
        "accept_corrections": bool(accept_corrections),
    }
    if pinned:
        binding["claim_id"] = case["claim_id"]
    if conclusions is not None:
        binding["accepted_conclusions"] = list(conclusions)
    if kinds is not None:
        binding["accepted_statement_kinds"] = list(kinds)
    binding.update(overrides)
    return binding


def _terms(bindings, rules, **extra):
    terms = {"attestation_bindings": list(bindings), "rules": list(rules)}
    terms.update(extra)
    return terms


def _create_rule_contract(
    service: ContractService,
    *,
    terms,
    parties=PARTIES,
    required_signers=None,
    creator: str = "user:alice",
    title: str = "attestation reference contract",
    kind: str = "RULES",
    trigger_policy=None,
    activate: bool = True,
    contract_id: str | None = None,
    signers=None,
) -> str:
    parties = list(parties)
    required_signers = list(required_signers or parties)
    cid = service.create_contract(
        kind=kind,
        title=title,
        terms=terms,
        parties=parties,
        required_signers=required_signers,
        actor_id=creator,
        trigger_policy=trigger_policy,
        contract_id=contract_id,
    )
    for signer in (signers if signers is not None else required_signers):
        service.sign_contract(contract_id=cid, signer=signer)
    if activate:
        service.activate_contract(contract_id=cid, actor_id=creator)
    return cid


def _open_exception_case(
    env,
    svc,
    *,
    key: str,
    outcome: str = "FOUND",
    object_ref: str = "contract:demo-1",
) -> dict:
    """Open a real exception-mode case and submit one trigger material (no tick)."""

    secret = f"SECRET-WORKING-PAPER-{key}"
    env.set_time(T1)
    case_id = open_case(
        svc,
        request=base_request(
            mode="EXCEPTION",
            fee=0.0,
            challenge_window_seconds=600,
            object_ref=object_ref,
        ),
        request_key=f"{key}-case",
        now=T1,
    )
    signal = "violation" if outcome == "FOUND" else "compliant"
    material = svc.submit_material(
        case_id=case_id,
        actor_id="user:client",
        title=f"{secret} records",
        text=f"{secret} body text",
        content={"signals": [signal], "trigger": True},
        visibility="CASE_PARTIES",
        request_key=f"{key}-material",
        now=T1,
    )
    return {
        "case_id": case_id,
        "material_id": material["material_id"],
        "secret": secret,
        "outcome": outcome,
    }


def _tick_issue(env, svc, case: dict, *, when: str = T1_30, key: str = "issue") -> dict:
    """Run the real attestation scheduler and capture the issued statement."""

    env.set_time(when)
    report = svc.tick(now=when)
    entries = [r for r in report.get("exception_reports", []) if r.get("case_id") == case["case_id"]]
    assert len(entries) == 1, report
    claim_id = entries[0]["claim_id"]
    claim = svc.get_claim("user:client", claim_id, as_of=when)
    assert claim["conclusion"] == case.get("outcome", "FOUND")
    assert claim["observation_start"] == T1
    assert claim["observation_end"] == when
    issued = dict(case)
    issued.update(
        {
            "claim_id": claim_id,
            "claim": claim,
            "window_start": T1,
            "window_end": when,
            "statement_kind": claim["statement_kind"],
        }
    )
    return issued


def _issue_claim(env, svc, *, key: str, outcome: str = "FOUND", **kwargs) -> dict:
    case = _open_exception_case(env, svc, key=key, outcome=outcome, **kwargs)
    return _tick_issue(env, svc, case, key=key)


def _rule_event_rows(contract_id: str) -> list[tuple[str, dict]]:
    rows = (
        get_connection()
        .execute(
            "SELECT event_id, payload_json FROM events WHERE contract_id = ? "
            "AND event_type LIKE '%rule_executed%' ORDER BY rowid",
            (contract_id,),
        )
        .fetchall()
    )
    return [(str(r["event_id"]), json.loads(r["payload_json"])) for r in rows]


def _rule_events(contract_id: str) -> list[dict]:
    return [payload for _eid, payload in _rule_event_rows(contract_id)]


def _contract_event_count(contract_id: str) -> int:
    row = (
        get_connection()
        .execute("SELECT COUNT(*) AS n FROM events WHERE contract_id = ?", (contract_id,))
        .fetchone()
    )
    return int(row["n"])


def _contract_event_types(contract_id: str) -> list[str]:
    rows = (
        get_connection()
        .execute("SELECT event_type FROM events WHERE contract_id = ? ORDER BY rowid", (contract_id,))
        .fetchall()
    )
    return [str(r["event_type"]) for r in rows]


def _ledger_count() -> int:
    row = get_connection().execute("SELECT COUNT(*) AS n FROM ledger_entries").fetchone()
    return int(row["n"])


def _ledger_for_event(event_id: str) -> list[tuple[str, float]]:
    rows = (
        get_connection()
        .execute(
            "SELECT account_id, delta FROM ledger_entries WHERE event_id = ? ORDER BY account_id",
            (event_id,),
        )
        .fetchall()
    )
    return [(str(r["account_id"]), float(r["delta"])) for r in rows]


def _sha_terms(terms: dict) -> str:
    canonical = json.dumps(terms, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _claim_count() -> int:
    row = get_connection().execute("SELECT COUNT(*) AS n FROM attestation_claims").fetchone()
    return int(row["n"])


def _cash_pair(env) -> tuple[float, float]:
    return env.cash("user:alice"), env.cash("user:bob")
