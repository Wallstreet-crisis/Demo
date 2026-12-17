"""Shared helpers for credit-history tests (P5).

All tests use the isolated real SQLite rooms from ``attestation_fixture``.  The
helpers only drive real services/contracts/company-fact functions so the credit
read model sees genuine records, ledger entries, events and disclosures.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from attestation_fixture import (  # noqa: E402
    T0,
    T1,
    T1_30,
    T2,
    T2_5,
    T2_6,
    T2_10,
    T3,
    T4,
    T5,
    base_request,
    material,
    offer_and_accept,
    open_case,
)

from ifrontier.infra.sqlite.db import get_connection  # noqa: E402
from ifrontier.infra.sqlite.event_store import SqliteEventStore  # noqa: E402
from ifrontier.infra.sqlite.ledger import get_snapshot  # noqa: E402
from ifrontier.services import credit_history as credit  # noqa: E402
from ifrontier.services.contracts import ContractService  # noqa: E402

T1_31 = "2026-12-17T10:31:00+00:00"
T1_32 = "2026-12-17T10:32:00+00:00"
T1_35 = "2026-12-17T10:35:00+00:00"
T1_15 = "2026-12-17T10:15:00+00:00"
T2_2 = "2026-12-17T11:02:00+00:00"
T2_3 = "2026-12-17T11:03:00+00:00"
T2_30 = "2026-12-17T11:30:00+00:00"
T6 = "2026-12-17T15:00:00+00:00"

UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
FORBIDDEN_KEYS = {
    "score",
    "credit_score",
    "rating",
    "rank",
    "ranking",
    "grade",
    "risk_level",
    "default_probability",
    "probability",
    "trust_score",
    "good_bad",
    "credit_grade",
}
FORBIDDEN_CLASSIFICATIONS = {
    "GOOD",
    "BAD",
    "FRAUD",
    "FRAUDSTER",
    "INTENTIONAL_DECEPTION",
    "DISHONEST",
    "TRUSTWORTHY",
    "LOW_RISK",
    "HIGH_RISK",
}


# ---------------------------------------------------------------------------
# Small query helpers
# ---------------------------------------------------------------------------


def query(observer: str | None, subject: str, *, as_of: str = T6, **kwargs) -> dict[str, Any]:
    return credit.build_credit_history(observer, subject, as_of=as_of, **kwargs)


def guarantee_disclosure(observer: str | None, subject: str, *, as_of: str = T6, **kwargs) -> dict[str, Any]:
    return credit.get_guarantee_disclosure(observer, subject, as_of=as_of, **kwargs)


def records_of(result: Mapping[str, Any], *, classification: str | None = None, category: str | None = None, record_type: str | None = None) -> list[dict[str, Any]]:
    out = []
    for record in result.get("records") or []:
        if classification is not None and record.get("classification") != classification:
            continue
        if category is not None and record.get("category") != category:
            continue
        if record_type is not None and record.get("record_type") != record_type:
            continue
        out.append(record)
    return out


def all_records(result: Mapping[str, Any]) -> list[dict[str, Any]]:
    """All visible records regardless of page size (test helper re-queries max page)."""
    return list(result.get("records") or [])


def blob(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def uuid_free(value: Any) -> Any:
    return json.loads(UUID_RE.sub("<id>", blob(value)))


def normalise_result(result: Mapping[str, Any]) -> dict[str, Any]:
    """UUID-normalised, order-independent view for two-world comparisons."""
    data = uuid_free(result)
    data["records"] = sorted(data["records"], key=lambda item: blob(item))
    return data


def assert_no_scoring(result: Mapping[str, Any]) -> None:
    def walk(value: Any) -> None:
        if isinstance(value, Mapping):
            for key, item in value.items():
                assert str(key).lower() not in FORBIDDEN_KEYS, f"forbidden scoring key: {key}"
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(result)
    for record in result.get("records") or []:
        assert str(record.get("classification") or "").upper() not in FORBIDDEN_CLASSIFICATIONS
    unknown_ids = {item.get("id"): item.get("status") for item in result.get("unknowns") or [] if isinstance(item, Mapping)}
    assert unknown_ids.get("intent_or_motive") == "not_determined"
    assert unknown_ids.get("total_exposure") == "unknown"


# ---------------------------------------------------------------------------
# Attestation flows
# ---------------------------------------------------------------------------


def challenge_policy(**overrides: Any) -> dict[str, Any]:
    policy: dict[str, Any] = {
        "eligible": ["PARTIES"],
        "deposit": 200.0,
        "max_challenges": 1,
        "on_overturn": {"payout_amount": 1000.0, "payout_to": "CHALLENGER"},
        "on_uphold": {"review_fee": 100.0, "review_fee_payer": "CHALLENGER"},
        "on_insufficient": {"review_fee": 100.0, "review_fee_payer": "SPLIT"},
    }
    policy.update(overrides)
    return policy


def independent_review() -> dict[str, Any]:
    return {"mode": "INDEPENDENT", "reviewer_service_id": "registry:review"}


def open_exception_case(
    env,
    svc,
    *,
    request_key: str,
    client_id: str = "user:client",
    subject_id: str = "user:subject",
    signals: Sequence[str] = ("violation",),
    trigger: bool = True,
    open_at: str = T1,
    tick_at: str | None = T1_30,
    request_overrides: Mapping[str, Any] | None = None,
) -> tuple[str, str | None, dict[str, Any]]:
    """Open a real EXCEPTION case, submit a material, tick and return ids."""
    kwargs: dict[str, Any] = {
        "mode": "EXCEPTION",
        "subject_id": subject_id,
        "fee": 0.0,
        "challenge_window_seconds": 300,
    }
    if request_overrides:
        kwargs.update(dict(request_overrides))
    request = base_request(**kwargs)
    case_id = open_case(svc, request=request, request_key=request_key, now=open_at, client_id=client_id)
    svc.submit_material(
        case_id=case_id,
        actor_id=client_id,
        title="evidence",
        text="evidence for the proposition",
        content={"signals": list(signals), "trigger": bool(trigger)},
        request_key=f"{request_key}-m1",
        now=open_at,
    )
    claim_id: str | None = None
    last_report: dict[str, Any] = {}
    if tick_at is not None:
        last_report = svc.tick(now=tick_at)
        for item in last_report.get("exception_reports") or []:
            if item.get("case_id") == case_id:
                claim_id = str(item.get("claim_id"))
                break
    return case_id, claim_id, last_report


def open_no_objection_case(
    env,
    svc,
    *,
    request_key: str,
    client_id: str = "user:client",
    subject_id: str = "user:subject",
    guarantee_limit: float = 0.0,
    challenge_window_seconds: int = 300,
    fee: float = 0.0,
    open_at: str = T1,
    request_overrides: Mapping[str, Any] | None = None,
) -> str:
    kwargs: dict[str, Any] = {
        "mode": "NO_OBJECTION",
        "subject_id": subject_id,
        "fee": fee,
        "guarantee_limit": guarantee_limit,
        "challenge_window_seconds": challenge_window_seconds,
        "responsibility_period_seconds": 0,
    }
    if request_overrides:
        kwargs.update(dict(request_overrides))
    request = base_request(**kwargs)
    return open_case(svc, request=request, request_key=request_key, now=open_at, client_id=client_id)


def open_periodic_case(
    env,
    svc,
    *,
    request_key: str,
    client_id: str = "user:client",
    subject_id: str = "user:subject",
    open_at: str = T1,
    interval: int = 1800,
    confirmed: bool = False,
    request_overrides: Mapping[str, Any] | None = None,
) -> str:
    kwargs: dict[str, Any] = {
        "mode": "PERIODIC",
        "subject_id": subject_id,
        "fee": 0.0,
        "challenge_window_seconds": 300,
        "observation_start": T1,
        "observation_end": T2,
        "report_interval_seconds": interval,
        "report_grace_seconds": 0,
        "report_miss_after_seconds": 0,
    }
    if request_overrides:
        kwargs.update(dict(request_overrides))
    request = base_request(**kwargs)
    case_id = open_case(svc, request=request, request_key=request_key, now=open_at, client_id=client_id)
    if confirmed:
        svc.submit_material(
            case_id=case_id,
            actor_id=client_id,
            title="compliance memo",
            text="records show compliance",
            content={"signals": ["compliant"]},
            request_key=f"{request_key}-m1",
            now=open_at,
        )
    return case_id


def submit_challenge(
    svc,
    *,
    case_id: str,
    claim_id: str | None,
    challenger_id: str = "user:subject",
    request_key: str,
    signals: Sequence[str] = ("compliant",),
    grounds: str = "replacement evidence changes the conclusion",
    now: str = T1_31,
) -> dict[str, Any]:
    content: dict[str, Any] = {}
    if signals is not None:
        content["signals"] = list(signals)
    return svc.submit_challenge(
        case_id=case_id,
        challenger_id=challenger_id,
        grounds=grounds,
        request_key=request_key,
        claim_id=claim_id,
        materials=[{"title": "replacement evidence", "text": "replacement", "content": content}],
        now=now,
    )


# ---------------------------------------------------------------------------
# Contracts
# ---------------------------------------------------------------------------


def cash_transfers(*, payer: str, payee: str, amount: float) -> list[dict[str, Any]]:
    return [{"from": payer, "to": payee, "asset_type": "CASH", "symbol": "CASH", "quantity": float(amount)}]


def equity_transfers(*, payer: str, payee: str, symbol: str = "ACME", quantity: float = 10.0) -> list[dict[str, Any]]:
    return [{"from": payer, "to": payee, "asset_type": "EQUITY", "symbol": symbol, "quantity": float(quantity)}]


def create_active_contract(
    env,
    *,
    terms: Mapping[str, Any],
    parties: Sequence[str],
    required_signers: Sequence[str],
    creator: str,
    now: str = T1,
    title: str = "credit test contract",
) -> tuple[str, ContractService]:
    env.set_time(now)
    service = ContractService(SqliteEventStore())
    contract_id = service.create_contract(
        kind="CUSTOM",
        title=title,
        terms=dict(terms),
        parties=list(parties),
        required_signers=list(required_signers),
        actor_id=creator,
    )
    for signer in required_signers:
        service.sign_contract(contract_id=contract_id, signer=signer)
    service.activate_contract(contract_id=contract_id, actor_id=creator)
    return contract_id, service


# ---------------------------------------------------------------------------
# Company facts / disclosures
# ---------------------------------------------------------------------------


def seed_company(symbol: str = "AAA", *, sector: str = "TECH", seed_price: float = 10.0) -> None:
    from ifrontier.infra.sqlite.companies import init_company_schema
    from ifrontier.infra.sqlite.securities import init_securities_schema, upsert_security

    init_securities_schema()
    upsert_security(symbol=symbol, sector=sector, seed_price=seed_price)
    init_company_schema()


def record_company_fact_for(
    *,
    event_id: str,
    symbol: str,
    state: str,
    occurred_at: datetime,
    now: datetime,
    reason: str = "trusted test fact",
    source_type: str = "PAYMENT_RECEIPT",
    evidence: Mapping[str, Any] | None = None,
):
    from ifrontier.services.company_facts import record_company_fact

    return record_company_fact(
        event_id=event_id,
        source_type=source_type,
        company_id=f"issuer:{symbol}",
        symbol=symbol,
        state=state,
        occurred_at=occurred_at,
        reason=reason,
        evidence=dict(evidence or {"receipt": event_id}),
        now=now,
    )


def approve_disclosure_for(*, event_id: str, disclosed_at: datetime, now: datetime, approved_by: str = "registry:approval"):
    from ifrontier.services.company_facts import approve_company_disclosure

    return approve_company_disclosure(
        event_id=event_id,
        approved_by=approved_by,
        disclosed_at=disclosed_at,
        now=now,
    )


def dt(value: str) -> datetime:
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# Fingerprint / read-only proof helpers
# ---------------------------------------------------------------------------


def db_fingerprint() -> dict[str, Any]:
    conn = get_connection()
    tables = [
        str(row["name"])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    ]
    out: dict[str, Any] = {"tables": tables}
    for table in tables:
        try:
            rows = conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid').fetchall()
        except Exception:
            rows = conn.execute(f'SELECT * FROM "{table}"').fetchall()
        payload = json.dumps([list(row) for row in rows], default=str, ensure_ascii=False, sort_keys=True)
        out[table] = {"count": len(rows), "sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest()}
    return out


def ledger_rows(account_id: str) -> list[dict[str, Any]]:
    rows = get_connection().execute(
        "SELECT entry_id, account_id, asset_type, symbol, delta, event_id, created_at "
        "FROM ledger_entries WHERE account_id = ? ORDER BY rowid",
        (str(account_id).lower(),),
    ).fetchall()
    return [dict(row) for row in rows]


def cash(account_id: str) -> float:
    return float(get_snapshot(str(account_id)).cash)
