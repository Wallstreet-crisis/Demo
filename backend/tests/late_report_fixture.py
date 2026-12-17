"""World builder for P6 experiment 1: the late report (design 18 E01 §7, §5-§10).

The scenario is built from real services only: a real isolated SQLite room,
``AttestationService`` (with the offline deterministic adapter), real
``ContractService`` payments and attestation-bound rules, real ``NewsService``
/ ``ChatService`` private intel, the public ``NewsEvidenceService`` pack flow,
and the read-only ``CreditHistoryService``.  No online model and no default
room database are touched, and no economic outcome is written directly.

Story (design 18 E01 §7):
* 甲 pays 乙 1,000,000 for a 180-day non-compete promise; breach compensation
  is 5,000,000 under a separate contract that binds C's periodic report.
* C (default agency) reports once every 30 days; the p1 report covers days
  30-60.  乙 actually used a consulting/training arrangement to help a
  competitor during that period, but C's original p1 report says NOT_FOUND.
* B discovers clues on day 120, obtains the real payment receipt on day 150,
  and on day 200 files a late challenge with an evidence pack assembled from
  B's private library, the real receipt, chat statements and public news.
* C's terms grant a responsibility period after the ordinary challenge
  window (experimental per-case ``challenge_policy.late_evidence``, default
  off).  Scenarios A-G vary the accepted terms and the evidence, never the
  real services or the ledger.

This module only holds setup/query helpers; scenario assertions live in
``test_late_report_scenario.py``.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from attestation_fixture import (  # noqa: E402
    MaliciousAdapter,
    SpyAdapter,
    T0,
    base_request,
    env,  # noqa: F401 - pytest fixture re-exported for the scenario module
    material,
    open_case,
)

from ifrontier.infra.sqlite.db import get_connection  # noqa: E402
from ifrontier.infra.sqlite.event_store import SqliteEventStore  # noqa: E402
from ifrontier.services import attestation_contract_refs as att_refs  # noqa: E402
from ifrontier.services import attestation_reference as reference  # noqa: E402
from ifrontier.services.attestation_registry import (  # noqa: E402
    AttestationNotFoundError,
    CHALLENGE_LATE,
    CHALLENGE_NO_REVIEW,
    CHALLENGE_OVERTURNED,
    CHALLENGE_UPHELD,
    CLAIM_ACTIVE,
    CLAIM_SUPERSEDED,
    CONCLUSION_DEFAULT_PASS,
    CONCLUSION_FOUND,
    CONCLUSION_INSUFFICIENT,
    CONCLUSION_NOT_FOUND,
    CONCLUSION_NO_REPORT,
)
from ifrontier.services.chat import ChatService  # noqa: E402
from ifrontier.services.contracts import ContractService  # noqa: E402
from ifrontier.services.credit_history import build_credit_history  # noqa: E402
from ifrontier.services.news import NewsService  # noqa: E402
from ifrontier.services.news_evidence import NewsEvidenceService  # noqa: E402

# ---------------------------------------------------------------------------
# Economic clock anchors (explicit; never wall-clock)
# ---------------------------------------------------------------------------

DAY = 86_400
START = datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc)


def day(n: int, *, hour: int = 9, minute: int = 0) -> str:
    """ISO timestamp for day ``n`` (day 0 = 2026-12-17T09:00:00+00:00)."""

    return (START + timedelta(days=n, hours=hour - 9, minutes=minute)).isoformat()


D0 = day(0)
D1 = day(1)
D2 = day(2)
D3 = day(3)
D5 = day(5)
D30 = day(30)
D60 = day(60)
D61 = day(61)
D70 = day(70)
D85 = day(85)
D86 = day(86)
D90 = day(90)
D95 = day(95)
D99 = day(99)
D100 = day(100)
D110 = day(110)
D120 = day(120)
D150 = day(150)
D180 = day(180)
D190 = day(190)
D199 = day(199)
D200 = day(200)
D200_1 = day(200, hour=10)
D200_2 = day(200, hour=12)
D201 = day(201)
D201_1 = day(201, hour=10)
D210 = day(210)
D211 = day(211)
D360 = day(360)
D361 = day(361)
D400 = day(400)

# ---------------------------------------------------------------------------
# Cast and accounts
# ---------------------------------------------------------------------------

JIA = "user:jia"  # 甲: case client, pays 乙 for the non-compete promise
YI = "user:yi"  # 乙: subject of C's certification, paid for the promise
B = "user:b"  # B: whistleblower; legitimate holder of the receipt and intel
OUTSIDER = "user:mallory"
PUBLIC = "public"

C = "registry:default"  # issuing agency
D = "registry:review"  # independent review seat
C_BOND = "registry:default:bond"
C_OPERATING = "registry:default:operating"
D_OPERATING = "registry:review:operating"

INFORMANT = "user:informant"
REPORTER = "user:reporter"
INFORMANT2 = "user:informant2"
INFORMANT3 = "user:informant3"
PROTOCOL = "attest-v1"

BASE_CASH: dict[str, float] = {
    JIA: 2_000_000.0,
    YI: 6_000_000.0,
    B: 500_000.0,
    OUTSIDER: 100_000.0,
    INFORMANT: 100_000.0,
    REPORTER: 100_000.0,
    INFORMANT2: 100_000.0,
    INFORMANT3: 100_000.0,
}
BOND_CASH = 2_000_000.0
RETAINER_FEE = 1_000_000.0
BREACH_AMOUNT = 5_000_000.0
TRAINING_FEE = 50_000.0
REWARD_AMOUNT = 200_000.0
# Real ChatService cost: B's wealth ratio vs 乙 triggers the 1,000 intro fee
# when B opens the PM thread (B -> 乙).  B also opens a PM with the informant,
# but there B is the richer requester so no fee is charged.
CHAT_INTRO_FEE = 1_000.0

CERT_FEE = 50_000.0
GUARANTEE_LIMIT = 200_000.0
CHALLENGE_DEPOSIT = 100_000.0
OVERTURN_PAYOUT = 120_000.0
OVERTURN_CLIENT_SHARE = 60_000.0
OVERTURN_SERVICE_FEE = 20_000.0
UPHOLD_REVIEW_FEE = 30_000.0
UPHOLD_FORFEIT = 10_000.0
INSUFFICIENT_FEE = 40_000.0

OBS_START = D0
OBS_END = D180
REPORT_INTERVAL = 30 * DAY
CHALLENGE_WINDOW = 30 * DAY
RESPONSIBILITY = 150 * DAY
PERIOD_TICKS = (D30, D60, D90, D120, D150, D180)
TARGET_PERIOD = 1  # days 30-60; report issued at D60, challengeable until D90
TARGET_OBS_START = D30
TARGET_OBS_END = D60

# ---------------------------------------------------------------------------
# Small database / ledger queries (read-only)
# ---------------------------------------------------------------------------


def event_id(contract_id: str, *logical_types: str) -> str:
    aliases: list[str] = []
    for logical in logical_types:
        aliases.extend([logical, "EventType." + logical.replace(".", "_").upper()])
    marks = ",".join("?" for _ in aliases)
    row = get_connection().execute(
        f"SELECT event_id FROM events WHERE contract_id = ? AND event_type IN ({marks}) "
        "ORDER BY occurred_at ASC, rowid ASC LIMIT 1",
        (contract_id, *aliases),
    ).fetchone()
    assert row is not None, f"no event {logical_types} for {contract_id}"
    return str(row["event_id"])


def event_count() -> int:
    return int(get_connection().execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"])


def ledger_count() -> int:
    return int(get_connection().execute("SELECT COUNT(*) AS n FROM ledger_entries").fetchone()["n"])


def ledger_rows(account_id: str) -> list[dict[str, Any]]:
    rows = get_connection().execute(
        "SELECT entry_id, account_id, asset_type, symbol, delta, event_id, created_at "
        "FROM ledger_entries WHERE account_id = ? ORDER BY rowid",
        (str(account_id).lower(),),
    ).fetchall()
    return [dict(row) for row in rows]


def ledger_for_event(event_id_value: str) -> list[tuple[str, float]]:
    rows = get_connection().execute(
        "SELECT account_id, delta FROM ledger_entries WHERE event_id = ? ORDER BY account_id",
        (event_id_value,),
    ).fetchall()
    return [(str(r["account_id"]), float(r["delta"])) for r in rows]


def settlement_ledger(settled_event_id: str) -> list[tuple[str, float]]:
    """Ledger legs of a manual ``contract.settled`` event (via its payload)."""

    row = get_connection().execute(
        "SELECT payload_json FROM events WHERE event_id = ?", (settled_event_id,)
    ).fetchone()
    assert row is not None, settled_event_id
    payload = json.loads(row["payload_json"])
    settlement = payload.get("settlement_event_id")
    return ledger_for_event(str(settlement)) if settlement else []


def rule_events(contract_id: str) -> list[dict[str, Any]]:
    rows = get_connection().execute(
        "SELECT payload_json FROM events WHERE contract_id = ? "
        "AND event_type LIKE '%rule_executed%' ORDER BY rowid",
        (contract_id,),
    ).fetchall()
    return [json.loads(r["payload_json"]) for r in rows]


def contract_event_types(contract_id: str) -> list[str]:
    rows = get_connection().execute(
        "SELECT event_type FROM events WHERE contract_id = ? ORDER BY rowid", (contract_id,)
    ).fetchall()
    return [str(r["event_type"]) for r in rows]


def reservation(case_id: str) -> dict[str, Any] | None:
    row = get_connection().execute(
        "SELECT * FROM attestation_bond_reservations WHERE ref_kind = 'CASE' AND ref_id = ?",
        (case_id,),
    ).fetchone()
    return dict(row) if row else None


def table_count(table: str) -> int:
    exists = get_connection().execute(
        "SELECT COUNT(*) AS n FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    if int(exists["n"]) == 0:
        return 0
    return int(get_connection().execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"])


def blob(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def texts(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def payments_by_key(att, case_id: str, *, observer: str = JIA) -> dict[str, dict[str, Any]]:
    return {row["payment_key"]: row for row in att.list_payments(observer_id=observer, case_id=case_id)}


def credit_history(att, observer: str, subject: str, *, as_of: str, limit: int = 500) -> dict[str, Any]:
    return build_credit_history(
        observer, subject, as_of=as_of, limit=limit, attestation=att
    )


def credit_records(
    result: Mapping[str, Any],
    *,
    classification: str | None = None,
    record_type: str | None = None,
    category: str | None = None,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for record in result.get("records") or []:
        if classification is not None and record.get("classification") != classification:
            continue
        if record_type is not None and record.get("record_type") != record_type:
            continue
        if category is not None and record.get("category") != category:
            continue
        out.append(record)
    return out


_FORBIDDEN_SCORING_KEYS = {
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
_FORBIDDEN_CLASSIFICATIONS = {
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


def assert_neutral_credit(result: Mapping[str, Any]) -> None:
    """No credit score/ranking, no motive/fraud classification, explicit unknowns."""

    def walk(value: Any) -> None:
        if isinstance(value, Mapping):
            for key, item in value.items():
                assert str(key).lower() not in _FORBIDDEN_SCORING_KEYS, f"forbidden scoring key: {key}"
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(result)
    for record in result.get("records") or []:
        assert str(record.get("classification") or "").upper() not in _FORBIDDEN_CLASSIFICATIONS
    unknowns = {
        item.get("id"): item.get("status")
        for item in result.get("unknowns") or []
        if isinstance(item, Mapping)
    }
    assert unknowns.get("intent_or_motive") == "not_determined"
    assert unknowns.get("total_exposure") == "unknown"


# ---------------------------------------------------------------------------
# Room, accounts and simple real payments
# ---------------------------------------------------------------------------


class World:
    """Mutable bag of services/ids for one isolated scenario room."""

    def __init__(self, env) -> None:
        self.env = env
        self.room: str = ""
        self.att = None
        self.contracts: ContractService | None = None
        self.news: NewsService | None = None
        self.chat: ChatService | None = None
        self.ev: NewsEvidenceService | None = None
        self.case_id: str = ""
        self.claim_ids: dict[int, str] = {}
        self.pack: dict[str, Any] = {}
        self.pack_items: dict[str, dict[str, Any]] = {}
        self.contracts_by_role: dict[str, str] = {}
        self.bindings_by_role: dict[str, dict[str, Any]] = {}
        self.refs_by_role: dict[str, str] = {}
        self.news_ids: dict[str, Any] = {}
        self.receipt_event: str = ""
        self.retainer_event: str = ""
        self.p1_claim_id: str = ""

    # -- convenient accessors ------------------------------------------------
    @property
    def attv(self):
        assert self.att is not None
        return self.att

    @property
    def contractsv(self) -> ContractService:
        assert self.contracts is not None
        return self.contracts

    @property
    def newsv(self) -> NewsService:
        assert self.news is not None
        return self.news

    @property
    def evv(self) -> NewsEvidenceService:
        assert self.ev is not None
        return self.ev

    def cash(self, account: str) -> float:
        return float(self.env.cash(account))

    def set_time(self, iso: str) -> None:
        self.env.set_time(iso)

    def tick(self, now: str) -> dict[str, Any]:
        self.env.set_time(now)
        return self.attv.tick(now=now)


def setup_room(
    env,
    *,
    name: str = "late-report",
    cash_overrides: Mapping[str, float] | None = None,
    bond_cash: float = BOND_CASH,
) -> World:
    """Fresh isolated SQLite room with the real services and funded accounts."""

    world = World(env)
    world.room = env.new_room(name=name, seed=False)
    env.set_time(D0)
    world.att = env.service()
    world.contracts = ContractService(SqliteEventStore())
    for account, amount in BASE_CASH.items():
        env.fund(account, amount)
    for account, amount in (cash_overrides or {}).items():
        env.fund(account, amount)
    if bond_cash:
        env.fund(C_BOND, bond_cash)
    return world


def cash_transfer(from_account: str, to_account: str, quantity: float) -> dict[str, Any]:
    return {
        "from": from_account,
        "to": to_account,
        "asset_type": "CASH",
        "symbol": "CASH",
        "quantity": float(quantity),
    }


def pay_once(
    world: World,
    *,
    payer: str,
    payee: str,
    amount: float,
    title: str,
    now: str,
    parties: Sequence[str] | None = None,
    creator: str | None = None,
) -> tuple[str, str]:
    """Create/sign/activate/settle a real one-shot payment contract.

    Returns ``(contract_id, settled_event_id)``.
    """

    parties_list = list(parties or [payer, payee])
    creator_id = creator or payer
    world.set_time(now)
    cid = world.contractsv.create_contract(
        kind="SERVICE",
        title=title,
        terms={
            "transfers": [cash_transfer(payer, payee, amount)],
            "note": title,
        },
        parties=parties_list,
        required_signers=parties_list,
        actor_id=creator_id,
    )
    for signer in parties_list:
        world.contractsv.sign_contract(contract_id=cid, signer=signer)
    world.contractsv.activate_contract(contract_id=cid, actor_id=creator_id)
    world.contractsv.settle_contract(contract_id=cid, actor_id=creator_id)
    return cid, event_id(cid, "contract.settled")


# ---------------------------------------------------------------------------
# Case terms / challenge policy
# ---------------------------------------------------------------------------


def challenge_policy(
    *,
    track: str | None = None,
    max_challenges: int = 1,
    deposit: float = CHALLENGE_DEPOSIT,
    payout: float = OVERTURN_PAYOUT,
    client_share: float = OVERTURN_CLIENT_SHARE,
    service_review_fee: float = OVERTURN_SERVICE_FEE,
    uphold_fee: float = UPHOLD_REVIEW_FEE,
    forfeit: float = UPHOLD_FORFEIT,
    insufficient_fee: float = INSUFFICIENT_FEE,
    eligible: Sequence[str] = ("PARTIES", B),
) -> dict[str, Any]:
    policy: dict[str, Any] = {
        "eligible": list(eligible),
        "deposit": deposit,
        "max_challenges": max_challenges,
        "on_uphold": {
            "review_fee": uphold_fee,
            "review_fee_payer": "CHALLENGER",
            "forfeit_to_service": forfeit,
        },
        "on_overturn": {
            "review_fee": service_review_fee,
            "review_fee_payer": "SERVICE",
            "payout_amount": payout,
            "payout_to": "CHALLENGER",
            "client_share": client_share,
        },
        "on_insufficient": {
            "review_fee": insufficient_fee,
            "review_fee_payer": "SPLIT",
        },
    }
    if track is not None:
        policy["late_evidence"] = {"allow": True, "track": track}
    return policy


def monitoring_request(
    *,
    mode: str = "PERIODIC",
    obs_start: str = OBS_START,
    obs_end: str = OBS_END,
    interval: int | None = REPORT_INTERVAL,
    fee: float = CERT_FEE,
    guarantee_limit: float = GUARANTEE_LIMIT,
    challenge_window_seconds: int = CHALLENGE_WINDOW,
    responsibility_period_seconds: int = RESPONSIBILITY,
    report_miss_after_seconds: int = 0,
    track: str | None = None,
    max_challenges: int = 1,
    review_policy: Mapping[str, Any] | None = None,
    challenge_policy_overrides: Mapping[str, Any] | None = None,
    authorized_readers: Sequence[str] = (B,),
    allowed_material_submitters: Sequence[str] = (B,),
    adapter_policy_extra: Mapping[str, Any] | None = None,
    subject_id: str = YI,
    object_ref: str = "business:non-compete-180d",
    proposition_text: str = (
        "乙在观察期内未直接或通过咨询公司向竞争对手提供实质技术支持"
    ),
) -> dict[str, Any]:
    request = base_request(
        mode=mode,
        obs_start=obs_start,
        obs_end=obs_end,
        subject_id=subject_id,
        object_ref=object_ref,
        challenge_window_seconds=challenge_window_seconds,
        fee=fee,
        guarantee_limit=guarantee_limit,
    )
    request["proposition_text"] = proposition_text
    request["responsibility_period_seconds"] = responsibility_period_seconds
    request["report_miss_after_seconds"] = report_miss_after_seconds
    request["report_grace_seconds"] = 0
    if interval is not None:
        request["report_interval_seconds"] = interval
    request["authorized_readers"] = list(authorized_readers)
    request["allowed_material_submitters"] = list(allowed_material_submitters)
    policy = challenge_policy(track=track, max_challenges=max_challenges)
    if challenge_policy_overrides:
        policy.update(dict(challenge_policy_overrides))
    request["challenge_policy"] = policy
    request["review_policy"] = dict(
        review_policy or {"mode": "INDEPENDENT", "reviewer_service_id": D}
    )
    request["adapter_policy"] = dict(request.get("adapter_policy") or {})
    request["adapter_policy"]["review_use_case_materials"] = True
    if adapter_policy_extra:
        request["adapter_policy"].update(dict(adapter_policy_extra))
    return request


def open_case_for(
    world: World,
    *,
    request: Mapping[str, Any],
    request_key: str,
    now: str = D0,
    client_id: str = JIA,
    service_id: str = C,
    operator_id: str = C,
) -> str:
    world.set_time(now)
    case_id = open_case(
        world.attv,
        request=dict(request),
        request_key=request_key,
        now=now,
        client_id=client_id,
        service_id=service_id,
        operator_id=operator_id,
    )
    return case_id


def submit_neutral_material(
    world: World,
    case_id: str,
    *,
    request_key: str,
    now: str = D0,
    text: str = "乙方说明：相关培训仅为普通客户支持，未向竞争者提供技术支持。",
    signals: Sequence[str] | None = None,
    actor_id: str = JIA,
) -> dict[str, Any]:
    """C's neutral intake material (no decisive signal by default)."""

    content: dict[str, Any] = {"note": "statement only; no decisive signal in the original materials"}
    if signals is not None:
        content["signals"] = list(signals)
    world.set_time(now)
    return world.attv.submit_material(
        case_id=case_id,
        actor_id=actor_id,
        title="C 的初步核验材料（乙方说明）",
        text=text,
        content=content,
        request_key=request_key,
        now=now,
    )


def issue_periodic_reports(
    world: World,
    case_id: str,
    *,
    ticks: Sequence[str] = PERIOD_TICKS,
    expect: str = CONCLUSION_NOT_FOUND,
) -> tuple[dict[int, str], list[dict[str, Any]]]:
    """Tick at each period end; returns period -> root claim id and reports."""

    claims: dict[int, str] = {}
    reports: list[dict[str, Any]] = []
    for index, when in enumerate(ticks):
        report = world.tick(when)
        assert report["errors"] == [], report["errors"]
        entries = [
            item
            for item in report["reports_issued"]
            if item.get("case_id") == case_id and item.get("period_index") == index
        ]
        assert len(entries) == 1, (index, when, report["reports_issued"])
        claim_id = str(entries[0]["claim_id"])
        claim = world.attv.get_claim(JIA, claim_id, as_of=when)
        assert claim["conclusion"] == expect, (index, claim["conclusion"])
        claims[index] = claim_id
        reports.append(report)
    return claims, reports


# ---------------------------------------------------------------------------
# Attestation-bound contracts (fixed version vs follow corrections)
# ---------------------------------------------------------------------------


def binding_for_period(
    case_id: str,
    *,
    follow: bool,
    period_index: int | None = TARGET_PERIOD,
    obs_start: str = TARGET_OBS_START,
    obs_end: str = TARGET_OBS_END,
    accepted_conclusions: Sequence[str] = (CONCLUSION_FOUND,),
) -> dict[str, Any]:
    return {
        "case_id": case_id,
        "observation_start": obs_start,
        "observation_end": obs_end,
        "protocol_version": PROTOCOL,
        "accept_corrections": bool(follow),
        "accepted_conclusions": list(accepted_conclusions),
    } | ({"period_index": int(period_index)} if period_index is not None else {})


def create_bound_contract(
    world: World,
    *,
    case_id: str,
    role: str,
    follow: bool,
    payer: str,
    payee: str,
    amount: float,
    title: str,
    now: str,
    parties: Sequence[str] | None = None,
    period_index: int | None = TARGET_PERIOD,
    obs_start: str = TARGET_OBS_START,
    obs_end: str = TARGET_OBS_END,
) -> tuple[str, dict[str, Any], str]:
    """Create a real once rule gated by ``attestation:<digest> == ACCEPTED``."""

    binding = binding_for_period(
        case_id,
        follow=follow,
        period_index=period_index,
        obs_start=obs_start,
        obs_end=obs_end,
    )
    ref = f"{att_refs.ATTESTATION_VAR_PREFIX}{reference.binding_digest(binding)}"
    parties_list = list(parties or [payer, payee])
    ref_operand = {"var": ref}
    terms = {
        "attestation_bindings": [binding],
        "rules": [
            {
                "rule_id": "r1",
                "schedule": {"type": "once"},
                "condition": {"op": "==", "left": ref_operand, "right": "ACCEPTED"},
                "actions": {"transfers": [cash_transfer(payer, payee, amount)]},
            }
        ],
        "note": title,
    }
    world.set_time(now)
    cid = world.contractsv.create_contract(
        kind="RULES",
        title=title,
        terms=terms,
        parties=parties_list,
        required_signers=parties_list,
        actor_id=payer,
    )
    for signer in parties_list:
        world.contractsv.sign_contract(contract_id=cid, signer=signer)
    world.contractsv.activate_contract(contract_id=cid, actor_id=payer)
    world.contracts_by_role[role] = cid
    world.bindings_by_role[role] = binding
    world.refs_by_role[role] = ref
    return cid, binding, ref


def run_bound_contract(
    world: World,
    role: str,
    *,
    actor_id: str,
    now: str,
) -> dict[str, Any]:
    """Run one attestation-bound contract and return its latest rule event."""

    cid = world.contracts_by_role[role]
    world.set_time(now)
    world.contractsv.run_rules(contract_id=cid, actor_id=actor_id)
    events = rule_events(cid)
    assert events, f"no rule event for {role} ({cid})"
    return events[-1]


# ---------------------------------------------------------------------------
# Real news / chat / receipt evidence world and public evidence pack
# ---------------------------------------------------------------------------


def _mk_card(news: NewsService, *, actor: str, text: str, kind: str = "LEAK", at: str = D120):
    card_id, _ = news.create_card(
        kind=kind,
        image_anchor_id=None,
        image_uri=None,
        truth_payload={"note": "private intel / statement only"},
        symbols=["YI"],
        tags=["late-report"],
        actor_id=actor,
        now=at,
    )
    variant_id, _ = news.emit_variant(
        card_id=card_id, author_id=actor, text=text, parent_variant_id=None, now=at
    )
    return card_id, variant_id


def _deliver(
    news: NewsService,
    variant_id: str,
    to_player: str,
    *,
    at: str = D120,
    reason: str = "PRIVATE_BRIEF",
    frm: str = INFORMANT,
) -> None:
    news.deliver_variant(
        variant_id=variant_id,
        to_player_id=to_player,
        from_actor_id=frm,
        visibility_level="NORMAL",
        delivery_reason=reason,
        now=at,
    )


def build_news_evidence(
    world: World,
    *,
    case_id: str,
    claim_id: str,
    receipt_event: str,
    compliant_story: bool = False,
    at_clue: str = D120,
    at_receipt: str = D150,
    at_pack: str = D200,
) -> None:
    """B's lawful private intel, real receipt, chat statements and public news.

    ``compliant_story=True`` builds the scenario-G world where the real payment
    was ordinary customer-support training (no violation signal).  Otherwise
    the story is the design-18 E01 §7 counterexample (training for a competitor
    wrapped as consulting).
    """

    news = NewsService(SqliteEventStore())
    chat = ChatService(event_store=SqliteEventStore())
    ev = NewsEvidenceService(event_store=SqliteEventStore(), attestation=world.attv)
    world.news = news
    world.chat = chat
    world.ev = ev

    # --- B's private intel library -------------------------------------------------
    world.set_time(at_clue)
    if compliant_story:
        card1, v1 = _mk_card(
            news,
            actor=INFORMANT,
            text="培训报名表：乙公司三名员工参加“客户支持与投诉处理”培训，讲师来自外部培训机构。",
            at=at_clue,
        )
        v2, _ = news.emit_variant(
            card_id=card1,
            author_id=REPORTER,
            text="转述：乙公司三名员工参加客户支持培训，讲师来自外部培训机构。",
            parent_variant_id=v1,
            now=at_clue,
        )
        card2, v3 = _mk_card(
            news,
            actor=INFORMANT2,
            text="付款回单线索：乙公司向培训机构支付 50,000，备注“客户支持培训”。",
            at=at_clue,
        )
        card_own, v_own = _mk_card(
            news,
            actor=INFORMANT3,
            text="匿名线人提供：客户支持培训签到表，未涉及竞争情报课程。",
            at=at_clue,
        )
    else:
        card1, v1 = _mk_card(
            news,
            actor=INFORMANT,
            text="培训报名表：乙公司三名员工报名“竞争情报与技术支持”课程，讲师来自咨询公司。",
            at=at_clue,
        )
        v2, _ = news.emit_variant(
            card_id=card1,
            author_id=REPORTER,
            text="转述：乙公司三名员工参加技术支持课程，讲师来自咨询公司。",
            parent_variant_id=v1,
            now=at_clue,
        )
        card2, v3 = _mk_card(
            news,
            actor=INFORMANT2,
            text="付款回单线索：咨询公司向培训讲师支付 50,000，备注“技术支持培训”。",
            at=at_clue,
        )
        card_own, v_own = _mk_card(
            news,
            actor=INFORMANT3,
            text="匿名线人提供：培训项目内部排班表与课程签到。",
            at=at_clue,
        )
    _deliver(news, v1, B, at=at_clue, frm=INFORMANT)
    _deliver(news, v2, B, at=at_clue, frm=REPORTER)
    _deliver(news, v3, B, at=at_clue, frm=INFORMANT2)
    _deliver(news, v_own, B, at=at_clue, reason="PURCHASED", frm=INFORMANT3)
    news.grant_ownership(card_id=card_own, to_user_id=B, granter_id=INFORMANT3, now=at_clue)

    # --- Public announcement (explicitly broadcast; not a finding) -----------------
    world.set_time(at_clue)
    card_pub, v_pub = _mk_card(
        news,
        actor="system",
        text=(
            "正式公告：本季度客户支持培训采购完成。"
            if compliant_story
            else "正式公告：本季度合规培训采购完成。"
        ),
        kind="DISCLOSURE",
        at=at_clue,
    )
    news.follow(follower_id=B, followee_id="system")
    news.broadcast_variant(
        variant_id=v_pub,
        channel="GLOBAL_MANDATORY",
        visibility_level="NORMAL",
        actor_id="system",
        now=at_clue,
    )

    # --- Chat statements (assertion-only material, never a world fact) -------------
    world.set_time(at_clue)
    pm_subject, _ = chat.open_pm(requester_id=B, target_id=YI)
    subject_msg = chat.send_pm_message(
        thread_id=pm_subject.thread_id,
        sender_id=YI,
        message_type="TEXT",
        content=(
            "那批培训只是普通客户支持，我们从未向竞争者提供技术支持。"
            if compliant_story
            else "那批培训只是普通客户支持，我们从未向竞争者提供技术支持。"
        ),
    )
    subject_msg_id = str(subject_msg.payload["message_id"])
    pm_informant, _ = chat.open_pm(requester_id=B, target_id=INFORMANT)
    informant_msg = chat.send_pm_message(
        thread_id=pm_informant.thread_id,
        sender_id=INFORMANT,
        message_type="TEXT",
        content="我是培训项目内部人员，报名表和讲师安排均由我经手。",
    )
    informant_msg_id = str(informant_msg.payload["message_id"])

    # --- B's statements / working draft (assertion-only) ---------------------------
    world.set_time(at_pack)
    decl_b = ev.declare(
        B,
        text=(
            "我的判断：该笔付款对应普通客户支持培训，不构成向竞争者提供技术支持；我先前的怀疑有误。"
            if compliant_story
            else "我的判断：付款回单与培训报名表对应同一批培训；乙的“普通客户支持”说法不实。"
        ),
        declared_at=at_pack,
        subject_ref=YI,
    )
    draft_b = ev.declare(
        B,
        text="内部工作假设：待核实讲师身份与课程内容，暂不对外。",
        declared_at=at_pack,
    )
    assert decl_b["ok"] and draft_b["ok"]

    world.news_ids = {
        "card1": card1,
        "v1": v1,
        "v2": v2,
        "card2": card2,
        "v3": v3,
        "v_own": v_own,
        "v_pub": v_pub,
        "subject_msg_id": subject_msg_id,
        "informant_msg_id": informant_msg_id,
        "decl_b_id": decl_b["declaration"]["declaration_id"],
        "draft_b_id": draft_b["declaration"]["declaration_id"],
    }

    # --- Assemble B's pack at day 200 from the lawful holdings ---------------------
    items = [
        {"variant_id": v1, "label": "培训报名表（原件）"},
        {"variant_id": v2, "label": "同源转述（培训报名表）"},
        {"variant_id": v3, "label": "付款回单线索（独立来源）"},
        {"event_id": receipt_event, "label": "培训服务采购合约结算凭证（真实收据）"},
        {"variant_id": v_pub, "label": "正式公告（公开）"},
        {"claim_id": claim_id, "label": "C 的原 p1 期报告"},
        {"message_id": subject_msg_id, "label": "乙的私人陈述（声明材料）"},
        {"kind": "declaration", "declaration_id": decl_b["declaration"]["declaration_id"], "label": "B 的说明（声明材料）"},
        {"message_id": informant_msg_id, "label": "线人身份底稿", "sharing": "REVIEWER_ONLY"},
        {"kind": "declaration", "declaration_id": draft_b["declaration"]["declaration_id"], "label": "B 的工作底稿", "draft": True},
        {"variant_id": v_own, "label": "B 购买的排班表情报"},
    ]
    pack = ev.build_pack(
        B,
        items=items,
        purpose="CASE",
        case_id=case_id,
        title="迟到的举报：证据包",
        summary="B 收集的培训课程、真实付款凭证、同源转述、私人陈述与底稿",
    )
    assert pack["ok"] is True, pack
    world.pack = pack
    world.pack_items = {item["item_id"]: item for item in pack["items"]}

    def find_item(*, version_id: str | None = None, kind: str | None = None) -> dict[str, Any]:
        for item in pack["items"]:
            if version_id is not None and item["version_id"] != version_id:
                continue
            if kind is not None and item["kind"] != kind:
                continue
            return item
        raise AssertionError(f"item not found: version_id={version_id!r} kind={kind!r}")

    # Store frequently used item ids as plain attributes on the world.
    world.news_ids.update(
        {
            "item_v1": find_item(version_id=v1)["item_id"],
            "item_v2": find_item(version_id=v2)["item_id"],
            "item_v3": find_item(version_id=v3)["item_id"],
            "item_receipt": find_item(version_id=receipt_event)["item_id"],
            "item_public": find_item(version_id=v_pub)["item_id"],
            "item_claim": find_item(version_id=claim_id)["item_id"],
            "item_subject_msg": find_item(version_id=subject_msg_id)["item_id"],
            "item_decl": find_item(kind="declaration", version_id=decl_b["declaration"]["declaration_id"])["item_id"],
            "item_draft": find_item(kind="declaration", version_id=draft_b["declaration"]["declaration_id"])["item_id"],
            "item_informant": find_item(version_id=informant_msg_id)["item_id"],
            "item_owned": find_item(version_id=v_own)["item_id"],
        }
    )


def submit_pack(
    world: World,
    *,
    case_id: str,
    signals: Mapping[str, Sequence[str]] | None,
    now: str = D200,
    request_key: str = "late-report-submit",
) -> dict[str, Any]:
    pack_id = world.pack["pack"]["pack_id"]
    world.set_time(now)
    result = world.evv.submit_pack_to_case(
        pack_id,
        case_id=case_id,
        actor_id=B,
        adapter_signals=dict(signals or {}),
        request_key=request_key,
        now=now,
    )
    assert result["ok"] is True, result
    return result


def challenge_spec(world: World, *, grounds: str, now: str = D200) -> dict[str, Any]:
    pack_id = world.pack["pack"]["pack_id"]
    world.set_time(now)
    spec = world.evv.challenge_material_spec(pack_id, actor_id=B, grounds=grounds, now=now)
    assert spec["ok"] is True, spec
    return spec["material"]


# ---------------------------------------------------------------------------
# High-level monitoring world (used by B, C and G)
# ---------------------------------------------------------------------------


def build_monitoring_world(
    env,
    *,
    track: str,
    compliant_story: bool = False,
    max_challenges: int = 1,
    review_policy: Mapping[str, Any] | None = None,
    challenge_policy_overrides: Mapping[str, Any] | None = None,
    guarantee_limit: float = GUARANTEE_LIMIT,
    responsibility_period_seconds: int = RESPONSIBILITY,
    with_news: bool = True,
    with_fixed: bool = True,
    with_follow: bool = True,
    with_reward: bool = True,
    name: str = "late-report",
) -> World:
    """Build the full 180-day monitoring world up to the day-200 pack.

    Returns the world *before* the pack is submitted / challenge is filed, so
    each scenario can decide signals, duplicate filings and review timing.
    """

    world = setup_room(env, name=name)
    att = world.attv
    contracts = world.contractsv

    # 1) 甲 pays 乙 the 1,000,000 non-compete fee at day 0 (real payment).
    retainer_cid, retainer_event = pay_once(
        world,
        payer=JIA,
        payee=YI,
        amount=RETAINER_FEE,
        title="180 天不竞争承诺报酬",
        now=D0,
    )
    world.retainer_event = retainer_event
    assert world.cash(YI) == BASE_CASH[YI] + RETAINER_FEE
    assert world.cash(JIA) == BASE_CASH[JIA] - RETAINER_FEE

    # 2) Open C's periodic monitoring case (30-day reports, 30-day ordinary
    #    challenge window, 150-day responsibility period -> close_at = day 360).
    request = monitoring_request(
        track=track,
        max_challenges=max_challenges,
        review_policy=review_policy,
        challenge_policy_overrides=challenge_policy_overrides,
        guarantee_limit=guarantee_limit,
        responsibility_period_seconds=responsibility_period_seconds,
    )
    case_id = open_case_for(world, request=request, request_key=f"{name}-case", now=D0)
    world.case_id = case_id
    assert world.cash(JIA) == BASE_CASH[JIA] - RETAINER_FEE - CERT_FEE
    assert world.cash(att.get_case(JIA, case_id)["escrow_account"]) == CERT_FEE
    res = reservation(case_id)
    if track is not None:
        assert res is not None and res["status"] == "ACTIVE" and res["amount"] == GUARANTEE_LIMIT
    submit_neutral_material(world, case_id, request_key=f"{name}-neutral", now=D0)

    # 3) C reports once per 30-day period; all original reports say NOT_FOUND
    #    because the original intake material carried no decisive signal.
    claims, reports = issue_periodic_reports(world, case_id)
    world.claim_ids = claims
    world.p1_claim_id = claims[TARGET_PERIOD]
    assert len(reports) == 6
    assert att.adapter_call_count(case_id=case_id) == 6
    # C's certification fee is released on the first substantive report; the
    # old fee is never reversed later even if a report is corrected.
    assert world.cash(C_OPERATING) == CERT_FEE
    assert world.cash(att.get_case(JIA, case_id)["escrow_account"]) == 0.0
    p1_claim = att.get_claim(JIA, world.p1_claim_id, as_of=D60)
    assert p1_claim["conclusion"] == CONCLUSION_NOT_FOUND
    assert p1_claim["challengeable_until"] == D90

    # 4) The real payment that B later obtains: 乙 paid B 50,000 for training.
    #    B is the payee/contract party, so B lawfully holds the receipt.
    training_title = (
        "客户支持培训服务采购（普通客户支持）"
        if compliant_story
        else "技术培训服务采购（竞争情报与技术支持课程）"
    )
    training_cid, receipt_event = pay_once(
        world,
        payer=YI,
        payee=B,
        amount=TRAINING_FEE,
        title=training_title,
        now=D150,
    )
    world.receipt_event = receipt_event
    assert world.cash(B) == BASE_CASH[B] + TRAINING_FEE

    # 5) Contracts binding C's p1 report:
    #    - "fixed" keeps the original p1 report (accept_corrections=False);
    #    - "follow" follows a later correction issued by D (accept_corrections=True);
    #    - "reward" (甲 -> B) follows the correction and pays B for the evidence.
    if with_fixed:
        create_bound_contract(
            world,
            case_id=case_id,
            role="breach_fixed",
            follow=False,
            payer=YI,
            payee=JIA,
            amount=BREACH_AMOUNT,
            title="违反不竞争承诺的约定赔偿（固定版 p1 报告）",
            now=D60,
        )
    if with_follow:
        create_bound_contract(
            world,
            case_id=case_id,
            role="breach_follow",
            follow=True,
            payer=YI,
            payee=JIA,
            amount=BREACH_AMOUNT,
            title="违反不竞争承诺的约定赔偿（跟随更正）",
            now=D60,
        )
    if with_reward:
        create_bound_contract(
            world,
            case_id=case_id,
            role="reward_follow",
            follow=True,
            payer=JIA,
            payee=B,
            amount=REWARD_AMOUNT,
            title="举报与证据奖励（跟随更正）",
            now=D60,
        )

    # 6) B's private intel, real receipt, chat, public news and evidence pack.
    if with_news:
        build_news_evidence(
            world,
            case_id=case_id,
            claim_id=world.p1_claim_id,
            receipt_event=receipt_event,
            compliant_story=compliant_story,
        )
        assert world.cash(B) == BASE_CASH[B] + TRAINING_FEE - CHAT_INTRO_FEE
        assert (
            world.cash(YI)
            == BASE_CASH[YI] + RETAINER_FEE - TRAINING_FEE + CHAT_INTRO_FEE
        )
    return world
