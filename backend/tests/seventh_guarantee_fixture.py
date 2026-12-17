"""Scenario fixture for 《第七份担保》 (design 18 E01 §7-§10 / P6 experiment 2).

This file only *drives real services* over an isolated SQLite room: it never
writes tables directly after the opening endowment (``env.fund``) and never
fakes a conclusion, payout or disclosure.  Every guarantee is an accepted
attestation case with a real bond reservation; every loan is a real RULES
contract whose repayment rule executes (or defaults on insufficient cash) at a
real economic time; every information payment is a settled service contract;
every evidence pack / disclosure goes through ``NewsEvidenceService``.

Two variants share one builder:

* ``normal``  all seven businesses complete normally (repaid, DEFAULT_PASS,
  bond released, zero adapter calls);
* ``mixed``   prior six: three normal, one actual trigger (B4) and two
  simultaneous triggers (B5/B6); the seventh guarantee is first refused for
  insufficient bond capacity and then offered degraded to available capacity.
  It is sold before the prior cases close and later defaulted/challenged so the
  shared bond, uncovered amount and recourse window are exercised.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.infra.sqlite.db import get_connection  # noqa: E402
from ifrontier.infra.sqlite.event_store import SqliteEventStore  # noqa: E402
from ifrontier.infra.sqlite.ledger import get_snapshot  # noqa: E402
from ifrontier.services.attestation_services import AttestationService  # noqa: E402
from ifrontier.services.chat import ChatService  # noqa: E402
from ifrontier.services.contracts import ContractService  # noqa: E402
from ifrontier.services.news import NewsService  # noqa: E402
from ifrontier.services.news_evidence import NewsEvidenceService  # noqa: E402

# ---------------------------------------------------------------------------
# Economic-time anchors (all explicit; never wall clock)
# ---------------------------------------------------------------------------

T_OPEN = "2026-12-17T09:00:00+00:00"
T_B4_TRIGGER = "2026-12-17T09:04:00+00:00"
T_QUOTE = "2026-12-17T09:05:00+00:00"
T_B7_OPEN = "2026-12-17T09:07:00+00:00"
T_INITIAL_TICK = "2026-12-17T09:10:00+00:00"
T_DIVERSION = "2026-12-17T09:12:00+00:00"
T_REPAY_DUE = "2026-12-17T09:15:00+00:00"
T_B4_CHALLENGE = "2026-12-17T09:16:00+00:00"
T_B4_REVIEW = "2026-12-17T09:20:00+00:00"
T_EVIDENCE = "2026-12-17T09:22:00+00:00"
T_SUBMIT = "2026-12-17T09:32:00+00:00"
T_B56_CHALLENGE = "2026-12-17T09:35:00+00:00"
T_OBS_END = "2026-12-17T09:30:00+00:00"
T_B7_OBS_END = "2026-12-17T10:40:00+00:00"
T_DEADLINE_TICK = "2026-12-17T10:30:00+00:00"
T_PUBLIC_DISCLOSE = "2026-12-17T10:35:00+00:00"
T_INVESTOR_PAY = "2026-12-17T10:36:00+00:00"
T_B7_DEFAULT = "2026-12-17T10:37:00+00:00"
T_GUARANTOR_PAY = "2026-12-17T10:40:00+00:00"
T_B_PUBLIC = "2026-12-17T10:45:00+00:00"
T_B7_CHALLENGE = "2026-12-17T10:50:00+00:00"
T_B7_TICK = "2026-12-17T11:40:00+00:00"
T_AFTER = "2026-12-17T11:45:00+00:00"

# Derived deadlines (half-open window + challenge window 3540s).
T_PRIOR_DEADLINE = "2026-12-17T10:29:00+00:00"
T_B4_CHALLENGEABLE_UNTIL = "2026-12-17T10:09:00+00:00"
T_B7_DEADLINE = "2026-12-17T11:39:00+00:00"

SERVICE_ID = "agency:guarantor"
OPERATOR_ID = "user:guarantor"
REVIEWER_ID = "registry:review"
BOND_ACCOUNT = "agency:guarantor:bond"
OPERATING_ACCOUNT = "agency:guarantor:operating"
REVIEWER_OPERATING = "registry:review:operating"

BANK = "user:bank"
CREDITOR = "user:creditor"
ENTERPRISE = "user:enterprise"
INVESTOR = "user:investor"
INVESTIGATOR = "user:b"
INFORMANT = "user:informant"
INFORMANT2 = "user:informant2"
REPORTER = "user:reporter"
SUPPLIER = "user:supplier"
MALLORY = "user:mallory"
BORROWER_A = "user:borrower_a"
BORROWER_B = "user:borrower_b"
BORROWER_C = "user:borrower_c"
BORROWER_D = "user:borrower_d"

BOND_ENDOWMENT = 15_000.0
LOAN_AMOUNT = 2_000.0
B4_AMOUNT = 2_500.0
B7_AMOUNT = 5_000.0
B7_GUARANTEE_REQUESTED = 5_000.0
B7_GUARANTEE_GRANTED = 2_500.0
FEE = 100.0
REVIEW_FEE = 100.0
DEPOSIT = 300.0
INVESTOR_PRICE = 1_200.0
GUARANTOR_PRICE = 1_500.0
RETAINER_PRICE = 200.0

PRIOR_KEYS = ("B1", "B2", "B3", "B4", "B5", "B6")

PROPOSITION_ID = "guaranteed-loan-repayment"
PROPOSITION_TEXT = (
    "在观察期内，被担保借款方未按约清偿该笔担保贷款（到期未还款或因资金被转付而无法清偿）"
)
PROPOSITION_DEFINITION = {
    "definition": (
        "Repayment default means the borrower fails to pay the guaranteed loan when due, "
        "including diverting the loan proceeds to a supplier so that the repayment account is empty."
    ),
    "positive_examples": [
        "到期日还款账户无款可扣、未归还本金",
        "借款方将贷款资金转付关联供应商且到期未还款",
    ],
    "negative_examples": ["按期足额归还本金", "经债权人同意的展期"],
    "scope_notes": "Only the stated observation window and the accepted materials are reviewed.",
}


# ---------------------------------------------------------------------------
# Small helpers (state read-back, not state writes)
# ---------------------------------------------------------------------------


def cash_total() -> float:
    """Sum of every account's CASH in this room (conservation check)."""
    rows = get_connection().execute("SELECT cash FROM accounts").fetchall()
    return round(sum(float(row["cash"]) for row in rows), 6)


def cash(account_id: str) -> float:
    """Current CASH balance of one account (real ledger-backed snapshot)."""
    return float(get_snapshot(str(account_id)).cash)


def cash_rows() -> dict[str, float]:
    rows = get_connection().execute("SELECT account_id, cash FROM accounts").fetchall()
    return {str(row["account_id"]): round(float(row["cash"]), 6) for row in rows}


def scenario_cash_total() -> float:
    """Cash held by scenario participants/accounts, excluding schema-seeded bots."""
    rows = get_connection().execute("SELECT account_id, cash FROM accounts").fetchall()
    return round(
        sum(
            float(row["cash"])
            for row in rows
            if not str(row["account_id"]).startswith(("mm:", "bot:"))
        ),
        6,
    )


def seeded_side_cash() -> float:
    """Cash held by schema-seeded market-maker/bot accounts (must stay untouched)."""
    rows = get_connection().execute("SELECT account_id, cash FROM accounts").fetchall()
    return round(
        sum(
            float(row["cash"])
            for row in rows
            if str(row["account_id"]).startswith(("mm:", "bot:"))
        ),
        6,
    )


def ledger_count() -> int:
    return int(get_connection().execute("SELECT COUNT(*) AS n FROM ledger_entries").fetchone()["n"])


def event_count() -> int:
    return int(get_connection().execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"])


def table_count(table: str) -> int:
    row = get_connection().execute(
        "SELECT COUNT(*) AS n FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    if int(row["n"]) == 0:
        return 0
    return int(get_connection().execute(f'SELECT COUNT(*) AS n FROM "{table}"').fetchone()["n"])


def event_id_for_contract(contract_id: str, *logical_types: str) -> str:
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


def find_item(pack: Mapping[str, Any], *, version_id: str | None = None, kind: str | None = None) -> dict[str, Any]:
    for item in pack.get("items") or []:
        if version_id is not None and str(item.get("version_id")) != str(version_id):
            continue
        if kind is not None and str(item.get("kind")) != kind:
            continue
        return item
    raise AssertionError(f"pack item not found: version_id={version_id!r} kind={kind!r}")


def contract_status(contracts: ContractService, contract_id: str) -> str:
    return str(contracts.get_contract(contract_id=contract_id)["status"])


# ---------------------------------------------------------------------------
# Request / policy builders
# ---------------------------------------------------------------------------


def guarantee_policy(
    *,
    payout_to: str = "CLIENT",
    payout_amount: float,
    eligible: Sequence[str] = ("PARTIES",),
    deposit: float = DEPOSIT,
    review_fee: float = REVIEW_FEE,
    max_challenges: int = 1,
) -> dict[str, Any]:
    return {
        "eligible": list(eligible),
        "deposit": float(deposit),
        "max_challenges": int(max_challenges),
        "on_overturn": {
            "payout_amount": float(payout_amount),
            "payout_to": str(payout_to),
            "review_fee": float(review_fee),
            "review_fee_payer": "SERVICE",
        },
        "on_uphold": {"review_fee": float(review_fee), "review_fee_payer": "CHALLENGER"},
        "on_insufficient": {"review_fee": float(review_fee), "review_fee_payer": "SPLIT"},
    }


def guarantee_request(
    *,
    subject_id: str,
    object_ref: str,
    guarantee_limit: float,
    mode: str = "NO_OBJECTION",
    obs_start: str = T_OPEN,
    obs_end: str = T_OBS_END,
    challenge_window_seconds: int = 3540,
    fee: float = FEE,
    payout_to: str = "CLIENT",
    payout_amount: float | None = None,
    eligible: Sequence[str] = ("PARTIES",),
    authorized_readers: Sequence[str] = (),
    allowed_submitters: Sequence[str] = (),
    review_use_case_materials: bool = False,
    allow_degrade_guarantee: bool = False,
) -> dict[str, Any]:
    if payout_amount is None:
        payout_amount = float(guarantee_limit) - REVIEW_FEE
    request: dict[str, Any] = {
        "mode": mode,
        "subject_id": subject_id,
        "object_ref": object_ref,
        "proposition_id": PROPOSITION_ID,
        "proposition_text": PROPOSITION_TEXT,
        "proposition_definition": dict(PROPOSITION_DEFINITION),
        "observation_start": obs_start,
        "observation_end": obs_end,
        "fee": float(fee),
        "guarantee_limit": float(guarantee_limit),
        "challenge_window_seconds": int(challenge_window_seconds),
        "challenge_deposit": DEPOSIT,
        "challenge_policy": guarantee_policy(
            payout_to=payout_to,
            payout_amount=payout_amount,
            eligible=eligible,
        ),
        "review_policy": {"mode": "INDEPENDENT", "reviewer_service_id": REVIEWER_ID},
        "adapter_policy": {
            "positive_signals": ["violation", "breach"],
            "negative_signals": ["compliant", "no_violation"],
            "empty_materials_conclusion": "INSUFFICIENT_MATERIAL",
            "no_signal_conclusion": "NOT_FOUND",
            "min_materials": 1,
        },
        "allow_degrade_guarantee": bool(allow_degrade_guarantee),
    }
    if authorized_readers:
        request["authorized_readers"] = list(authorized_readers)
    if allowed_submitters:
        request["allowed_material_submitters"] = list(allowed_submitters)
    if review_use_case_materials:
        request["adapter_policy"]["review_use_case_materials"] = True
    return request


def open_guarantee_case(
    svc: AttestationService,
    *,
    request_key: str,
    client_id: str,
    subject_id: str,
    object_ref: str,
    guarantee_limit: float,
    open_at: str,
    **request_kwargs: Any,
) -> dict[str, Any]:
    """Request -> service offer -> client accept; returns quote id, case id."""
    request = guarantee_request(
        subject_id=subject_id,
        object_ref=object_ref,
        guarantee_limit=guarantee_limit,
        **request_kwargs,
    )
    quote = svc.request_quote(
        actor_id=client_id,
        service_id=SERVICE_ID,
        request=request,
        request_key=f"{request_key}:request",
        now=open_at,
    )
    offered = svc.respond_to_request(
        quote_id=quote["quote_id"],
        actor_id=OPERATOR_ID,
        decision="ACCEPT",
        now=open_at,
    )
    accepted = svc.accept_quote(
        quote_id=offered["quote_id"], actor_id=client_id, now=open_at
    )
    return {
        "quote_id": quote["quote_id"],
        "quote": quote,
        "offered": offered,
        "case_id": accepted["case_id"],
        "accepted": accepted,
        "request": request,
    }


# ---------------------------------------------------------------------------
# Contracts: real funding, real RULES loans, real service purchases
# ---------------------------------------------------------------------------


def settle_simple_contract(
    env: Any,
    contracts: ContractService,
    *,
    payer: str,
    payee: str,
    amount: float,
    at: str,
    title: str,
    note: str = "",
    payee_must_sign: bool = True,
) -> str:
    """Create -> sign -> activate -> settle one CASH transfer contract."""
    env.set_time(at)
    terms: dict[str, Any] = {
        "transfers": [
            {
                "from": payer,
                "to": payee,
                "asset_type": "CASH",
                "symbol": "CASH",
                "quantity": float(amount),
            }
        ]
    }
    if note:
        terms["note"] = note
    required = [payer, payee] if payee_must_sign else [payer]
    contract_id = contracts.create_contract(
        kind="SERVICE",
        title=title,
        terms=terms,
        parties=[payer, payee],
        required_signers=required,
        actor_id=payer,
    )
    for signer in required:
        contracts.sign_contract(contract_id=contract_id, signer=signer)
    contracts.activate_contract(contract_id=contract_id, actor_id=payer)
    contracts.settle_contract(contract_id=contract_id, actor_id=payer)
    return contract_id


def _loan_terms(
    *,
    creditor: str,
    borrower: str,
    amount: float,
    repay_amount: float,
    repay_after_seconds: int,
    note: str,
) -> dict[str, Any]:
    def leg(frm: str, to: str, quantity: float) -> dict[str, Any]:
        return {
            "from": frm,
            "to": to,
            "asset_type": "CASH",
            "symbol": "CASH",
            "quantity": float(quantity),
        }

    return {
        "rules": [
            {
                "rule_id": "disburse",
                "schedule": {"type": "once"},
                "condition": True,
                "actions": {"transfers": [leg(creditor, borrower, amount)]},
            },
            {
                "rule_id": "repay",
                "schedule": {
                    "type": "interval",
                    "interval_seconds": int(repay_after_seconds),
                    "max_runs": 1,
                    "first_run": "after_interval",
                },
                "condition": True,
                "actions": {"transfers": [leg(borrower, creditor, repay_amount)]},
            },
        ],
        "note": note,
    }


def create_loan_contract(
    env: Any,
    contracts: ContractService,
    *,
    creditor: str,
    borrower: str,
    amount: float,
    repay_amount: float,
    repay_after_seconds: int,
    at: str,
    title: str,
    note: str = "guaranteed loan: disburse once, repay after the agreed interval",
) -> str:
    env.set_time(at)
    return contracts.create_contract(
        kind="RULES",
        title=title,
        terms=_loan_terms(
            creditor=creditor,
            borrower=borrower,
            amount=amount,
            repay_amount=repay_amount,
            repay_after_seconds=repay_after_seconds,
            note=note,
        ),
        parties=[creditor, borrower],
        required_signers=[creditor, borrower],
        actor_id=creditor,
    )


def activate_and_disburse_loan(
    env: Any,
    contracts: ContractService,
    contract_id: str,
    *,
    creditor: str,
    borrower: str,
    at: str,
) -> None:
    env.set_time(at)
    contracts.sign_contract(contract_id=contract_id, signer=creditor)
    contracts.sign_contract(contract_id=contract_id, signer=borrower)
    contracts.activate_contract(contract_id=contract_id, actor_id=creditor)
    contracts.run_rules(contract_id=contract_id, actor_id=creditor)


# ---------------------------------------------------------------------------
# World: seed, fund, register
# ---------------------------------------------------------------------------


OPENING_CASH = 100_000.0
ACCOUNTS = (
    BANK,
    CREDITOR,
    OPERATOR_ID,
    INVESTOR,
    INVESTIGATOR,
    ENTERPRISE,
    BORROWER_A,
    BORROWER_B,
    BORROWER_C,
    BORROWER_D,
    SUPPLIER,
    MALLORY,
    INFORMANT,
    INFORMANT2,
    REPORTER,
)


def seed_accounts(env: Any) -> None:
    """Seed opening endowments (fixture-only): 12 accounts x 100,000 = 1,200,000.

    Every participant is funded above the legacy bankruptcy threshold (2,720)
    so signing/settling is not blocked by the old victory screen; no account is
    below the threshold at any point in the scenario.
    """
    for account_id in ACCOUNTS:
        env.fund(account_id, OPENING_CASH)


def register_guarantor(svc: AttestationService, *, now: str = T_OPEN) -> dict[str, Any]:
    return svc.register_service(
        operator_id=OPERATOR_ID,
        service_id=SERVICE_ID,
        display_name="第七担保行（玩家担保机构）",
        pricing={"one_time_fee": FEE, "currency": "CASH"},
        capabilities=["NO_OBJECTION", "EXCEPTION"],
        domains=["guarantee", "credit"],
        bond_account=BOND_ACCOUNT,
        operating_account=OPERATING_ACCOUNT,
        liability_limit=15_000.0,
        reviewer_service_id=REVIEWER_ID,
        terms={
            "role": "ISSUER",
            "disclosure": "private guarantee cases are not automatically public or broadcast",
        },
        metadata={"persona": "已承担多笔私人担保，拟出售第七份", "public_disclosure_allowed": False},
        now=now,
    )


def fund_bond(env: Any, contracts: ContractService) -> str:
    """Fund the bond account from the guarantor's real opening cash."""
    return settle_simple_contract(
        env,
        contracts,
        payer=OPERATOR_ID,
        payee=BOND_ACCOUNT,
        amount=BOND_ENDOWMENT,
        at=T_OPEN,
        title="担保机构初始保证金注资（真实转账）",
        note="opening bond capital transferred from the operator's own balance",
        payee_must_sign=False,
    )


# ---------------------------------------------------------------------------
# Timeline steps used by the builder
# ---------------------------------------------------------------------------


def _open_prior_cases(env: Any, svc: AttestationService, prior: dict[str, dict[str, Any]], *, variant: str) -> None:
    env.set_time(T_OPEN)
    for key in PRIOR_KEYS:
        spec = prior[key]
        amount = float(spec["amount"])
        is_b4 = key == "B4"
        is_b56 = key in {"B5", "B6"}
        mode = "EXCEPTION" if (is_b4 and variant == "mixed") else "NO_OBJECTION"
        eligible = ("PARTIES", INVESTIGATOR) if (is_b56 and variant == "mixed") else ("PARTIES",)
        readers = (INVESTIGATOR,) if (is_b56 and variant == "mixed") else ()
        submitters = (INVESTIGATOR,) if (is_b56 and variant == "mixed") else ()
        payout_to = "CHALLENGER" if (is_b4 and variant == "mixed") else "CLIENT"
        opened = open_guarantee_case(
            svc,
            request_key=f"{key.lower()}-guarantee",
            client_id=CREDITOR,
            subject_id=spec["borrower"],
            object_ref=f"contract:{spec['contract_id']}",
            guarantee_limit=amount,
            open_at=T_OPEN,
            mode=mode,
            payout_to=payout_to,
            payout_amount=amount - REVIEW_FEE,
            eligible=eligible,
            authorized_readers=readers,
            allowed_submitters=submitters,
            review_use_case_materials=bool(readers),
        )
        spec.update(
            {
                "case_id": opened["case_id"],
                "client": CREDITOR,
                "subject": spec["borrower"],
                "mode": mode,
                "quote": opened["quote"],
                "offered": opened["offered"],
                "open_result": opened["accepted"],
            }
        )


def _activate_prior_loans(env: Any, contracts: ContractService, prior: dict[str, dict[str, Any]]) -> None:
    env.set_time(T_OPEN)
    for key in PRIOR_KEYS:
        spec = prior[key]
        activate_and_disburse_loan(
            env,
            contracts,
            spec["contract_id"],
            creditor=CREDITOR,
            borrower=spec["borrower"],
            at=T_OPEN,
        )


def _sell_seventh_guarantee(
    env: Any,
    svc: AttestationService,
    contracts: ContractService,
    *,
    variant: str,
) -> dict[str, Any]:
    """Bank requests a 5,000 guarantee while prior reservations are active.

    1) full 5,000 request -> BondCapacityError (refused before any offer);
    2) allow_degrade_guarantee request -> offered, degraded to available 2,500;
    3) client accepts -> real case, 2,500 reservation, 100 fee escrowed;
    4) replay accept -> idempotent (no second fee or reservation);
    5) loan contract activated and disbursed at 09:07.
    """
    env.set_time(T_QUOTE)
    loan_cid = create_loan_contract(
        env,
        contracts,
        creditor=BANK,
        borrower=ENTERPRISE,
        amount=B7_AMOUNT,
        repay_amount=B7_AMOUNT,
        repay_after_seconds=5400,
        at=T_QUOTE,
        title="第七份担保贷款：银行向融资企业放款",
        note="seventh guaranteed loan; repayment due 90 minutes after activation",
    )
    common = dict(
        subject_id=ENTERPRISE,
        object_ref=f"contract:{loan_cid}",
        guarantee_limit=B7_GUARANTEE_REQUESTED,
        mode="NO_OBJECTION",
        obs_start=T_QUOTE,
        obs_end=T_B7_OBS_END,
        payout_to="CLIENT",
        payout_amount=B7_GUARANTEE_GRANTED - REVIEW_FEE,
        eligible=("PARTIES", INVESTIGATOR),
        authorized_readers=(INVESTIGATOR,),
        allowed_submitters=(INVESTIGATOR,),
        review_use_case_materials=True,
    )

    # 1) Full 5,000 is refused: prior reservations leave only 2,500 available.
    full_request = guarantee_request(**common, allow_degrade_guarantee=False)
    quote_full = svc.request_quote(
        actor_id=BANK,
        service_id=SERVICE_ID,
        request=full_request,
        request_key="b7-quote-full-5000",
        now=T_QUOTE,
    )
    from ifrontier.services.attestation_registry import BondCapacityError

    full_error: str | None = None
    try:
        svc.respond_to_request(
            quote_id=quote_full["quote_id"], actor_id=OPERATOR_ID, decision="ACCEPT", now=T_QUOTE
        )
    except BondCapacityError as exc:
        full_error = str(exc)
    withdrawn = svc.reject_offer(
        quote_id=quote_full["quote_id"],
        actor_id=BANK,
        note="bond capacity insufficient; requesting a degraded offer",
        now=T_QUOTE,
    )

    # 2) Degraded path: offered at available capacity (2,500), not the requested 5,000.
    degrade_request = guarantee_request(**common, allow_degrade_guarantee=True)
    quote_degrade = svc.request_quote(
        actor_id=BANK,
        service_id=SERVICE_ID,
        request=degrade_request,
        request_key="b7-quote-degrade",
        now=T_QUOTE,
    )
    offered = svc.respond_to_request(
        quote_id=quote_degrade["quote_id"], actor_id=OPERATOR_ID, decision="ACCEPT", now=T_QUOTE
    )
    quote_view = svc.get_quote(observer_id=BANK, quote_id=quote_degrade["quote_id"])

    # 3) Client accepts the degraded offer at 09:07.
    env.set_time(T_B7_OPEN)
    accepted = svc.accept_quote(
        quote_id=quote_degrade["quote_id"], actor_id=BANK, now=T_B7_OPEN
    )
    # 4) Replay of the same acceptance must be idempotent.
    accepted_again = svc.accept_quote(
        quote_id=quote_degrade["quote_id"], actor_id=BANK, now=T_B7_OPEN
    )
    # 5) Real loan contract activation + disbursement.
    activate_and_disburse_loan(
        env, contracts, loan_cid, creditor=BANK, borrower=ENTERPRISE, at=T_B7_OPEN
    )
    return {
        "loan_contract_id": loan_cid,
        "full_request": full_request,
        "full_quote": quote_full,
        "full_error": full_error,
        "full_withdrawn": withdrawn,
        "degrade_request": degrade_request,
        "degrade_quote": quote_degrade,
        "offered": offered,
        "quote_view": quote_view,
        "case_id": accepted["case_id"],
        "accepted": accepted,
        "accepted_replay": accepted_again,
    }


def _mixed_diversions_and_retainer(
    env: Any, contracts: ContractService, prior: dict[str, dict[str, Any]], b7: dict[str, Any]
) -> dict[str, Any]:
    """Borrowers divert *all* their cash to a supplier; creditor hires B.

    Sweeping the whole balance (opening endowment + loan proceeds) is what
    makes the repayment rules genuinely default on insufficient cash at 09:15
    instead of being quietly repaid out of the test opening endowment.
    """
    env.set_time(T_DIVERSION)

    def sweep(payer: str, title: str) -> str:
        balance = round(float(get_snapshot(payer).cash), 6)
        return settle_simple_contract(
            env,
            contracts,
            payer=payer,
            payee=SUPPLIER,
            amount=balance,
            at=T_DIVERSION,
            title=title,
            note="borrower transfers its full cash balance to the supplier",
        )

    out: dict[str, Any] = {}
    out["supplier_c"] = sweep(
        BORROWER_C, "借款方C将全部资金转付关联供应商（资金转出）"
    )
    out["supplier_d"] = sweep(
        BORROWER_D, "借款方D将全部资金转付关联供应商（资金转出）"
    )
    out["supplier_enterprise"] = sweep(
        ENTERPRISE, "融资企业将全部资金转付关联供应商（资金转出）"
    )
    out["retainer"] = settle_simple_contract(
        env,
        contracts,
        payer=CREDITOR,
        payee=INVESTIGATOR,
        amount=RETAINER_PRICE,
        at=T_DIVERSION,
        title="担保追偿调查服务（债权人委托调查者）",
        note="real investigation income for the investigator before any evidence sale",
    )
    out["retainer_event_id"] = event_id_for_contract(out["retainer"], "contract.settled")
    return out




# ---------------------------------------------------------------------------
# Evidence packs, information-market deals and timeline helpers live in
# seventh_guarantee_information_fixture (imported lazily by the builder).
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Main builder
# ---------------------------------------------------------------------------


def build_seven_guarantee_world(env: Any, *, variant: str = "mixed") -> dict[str, Any]:
    """Build the 《第七份担保》 scenario over a fresh isolated room.

    ``variant="normal"``: all seven businesses complete; no divergence, no
    challenges, no information market (points 1 and 2: no preset failure).
    ``variant="mixed"``: three normal + one trigger (B4) + two simultaneous
    triggers (B5/B6) + degraded seventh guarantee; full information market.
    """
    assert variant in {"normal", "mixed"}
    from seventh_guarantee_information_fixture import (
        _build_evidence_library,
        _information_market_deals,
        _public_statements_and_refusals,
        _run_repayments,
        _submit_and_challenge,
    )

    mixed = variant == "mixed"
    room = env.new_room(name=f"seventh-{variant}", seed=False)
    env.set_time(T_OPEN)
    seed_accounts(env)
    total_at_open = scenario_cash_total()
    seeded_cash = seeded_side_cash()
    assert total_at_open == OPENING_CASH * len(ACCOUNTS)
    assert cash_total() == round(total_at_open + seeded_cash, 6)

    svc = env.service()
    contracts = ContractService(SqliteEventStore())
    news = NewsService(SqliteEventStore())
    chat = ChatService(event_store=SqliteEventStore())
    evidence = NewsEvidenceService(event_store=SqliteEventStore(), attestation=svc)
    news.ensure_bot_users(
        [BANK, CREDITOR, INVESTOR, INVESTIGATOR, ENTERPRISE, MALLORY]
    )
    register_guarantor(svc)
    funding_cid = fund_bond(env, contracts)
    assert scenario_cash_total() == total_at_open
    assert cash_total() == round(total_at_open + seeded_cash, 6)

    # --- prior six loan contracts (DRAFT), guarantee cases, then disbursement ---
    prior: dict[str, dict[str, Any]] = {}
    for index, key in enumerate(PRIOR_KEYS, start=1):
        borrower = {
            "B1": BORROWER_A,
            "B2": BORROWER_A,
            "B3": BORROWER_B,
            "B4": BORROWER_C,
            "B5": BORROWER_D,
            "B6": BORROWER_D,
        }[key]
        amount = B4_AMOUNT if key == "B4" else LOAN_AMOUNT
        contract_id = create_loan_contract(
            env,
            contracts,
            creditor=CREDITOR,
            borrower=borrower,
            amount=amount,
            repay_amount=amount,
            repay_after_seconds=900,
            at=T_OPEN,
            title=f"第{index}笔担保贷款（{key}）",
            note=f"guaranteed loan {key}; repayment due 15 minutes after activation",
        )
        prior[key] = {
            "key": key,
            "borrower": borrower,
            "amount": amount,
            "contract_id": contract_id,
        }

    _open_prior_cases(env, svc, prior, variant=variant)
    _activate_prior_loans(env, contracts, prior)

    # --- seventh guarantee: refused at 5,000, then degraded to actual capacity --
    b7 = _sell_seventh_guarantee(env, svc, contracts, variant=variant)

    # --- normal variant: everyone repays; no trigger, no challenge, no evidence --
    if not mixed:
        _run_repayments(env, contracts, prior, b7, mixed=False)
        env.set_time(T_DEADLINE_TICK)
        report_1030 = svc.tick(now=T_DEADLINE_TICK)
        env.set_time(T_B7_TICK)
        report_1140 = svc.tick(now=T_B7_TICK)
        return {
            "variant": variant,
            "room": room,
            "svc": svc,
            "contracts": contracts,
            "news": news,
            "chat": chat,
            "evidence": evidence,
            "funding_contract_id": funding_cid,
            "prior": prior,
            "b7": b7,
            "cases": {**{k: v["case_id"] for k, v in prior.items()}, "B7": b7["case_id"]},
            "loan_contract_ids": {**{k: v["contract_id"] for k, v in prior.items()}, "B7": b7["loan_contract_id"]},
            "reports": {"deadline": report_1030, "b7": report_1140},
            "total_at_open": total_at_open,
            "seeded_cash": seeded_cash,
        }

    # --- mixed variant -----------------------------------------------------------
    env.set_time(T_B4_TRIGGER)
    svc.submit_material(
        case_id=prior["B4"]["case_id"],
        actor_id=CREDITOR,
        title="债权人初步说明：借款方称将按期还款",
        text="借款方口头说明会按期还款；暂无进一步凭证。",
        content={"signals": ["compliant"], "trigger": True},
        request_key="b4-trigger-material",
        now=T_B4_TRIGGER,
    )
    env.set_time(T_INITIAL_TICK)
    report_initial = svc.tick(now=T_INITIAL_TICK)
    b4_initial_claim = next(
        item["claim_id"] for item in report_initial["exception_reports"] if item["case_id"] == prior["B4"]["case_id"]
    )

    diversions = _mixed_diversions_and_retainer(env, contracts, prior, b7)
    _run_repayments(env, contracts, prior, b7, mixed=True)

    env.set_time(T_B4_CHALLENGE)
    ch_b4 = svc.submit_challenge(
        case_id=prior["B4"]["case_id"],
        challenger_id=CREDITOR,
        claim_id=b4_initial_claim,
        grounds="到期日未收到还款；借款方已把贷款资金转付供应商。",
        request_key="b4-challenge",
        materials=[
            {
                "title": "到期未还及资金流向",
                "text": "还款日未收到任何还款；借款方将贷款资金支付给供应商。",
                "content": {"signals": ["violation"]},
            }
        ],
        now=T_B4_CHALLENGE,
    )
    env.set_time(T_B4_REVIEW)
    report_b4 = svc.tick(now=T_B4_REVIEW)

    library = _build_evidence_library(
        env,
        svc=svc,
        news=news,
        chat=chat,
        evidence=evidence,
        retainer_event_id=diversions["retainer_event_id"],
    )

    submitted = _submit_and_challenge(
        env, svc, evidence, library, prior, b5_late_claim=True
    )

    # Deadline tick: late filing is already recorded; B1-B3 pass, B5/B6 overturn.
    env.set_time(T_DEADLINE_TICK)
    report_1030 = svc.tick(now=T_DEADLINE_TICK)

    no_objection_claims = {
        item["case_id"]: item["claim_id"] for item in report_1030["no_objection_passes"]
    }
    claims: dict[str, str] = {
        "B1": no_objection_claims[prior["B1"]["case_id"]],
        "B2": no_objection_claims[prior["B2"]["case_id"]],
        "B3": no_objection_claims[prior["B3"]["case_id"]],
        "B4_original": b4_initial_claim,
        "B4": next(
            item["claim_id"]
            for item in report_b4["challenges_reviewed"]
            if item["challenge_id"] == ch_b4["challenge_id"]
        ),
        "B5": next(
            item["claim_id"]
            for item in report_1030["challenges_reviewed"]
            if item["challenge_id"] == submitted["ch_b5"]["challenge_id"]
        ),
        "B6": next(
            item["claim_id"]
            for item in report_1030["challenges_reviewed"]
            if item["challenge_id"] == submitted["ch_b6"]["challenge_id"]
        ),
    }
    # B4 correction claim id (from the review ruling's new claim id).
    b4_case_view = svc.get_case(CREDITOR, prior["B4"]["case_id"], as_of=T_B4_REVIEW)
    root_claim = b4_initial_claim
    b4_final_claim = b4_case_view["current_claims"][root_claim]
    claims["B4"] = b4_final_claim

    disclosure = _public_statements_and_refusals(
        env, svc, claims=claims, b4_correction_id=b4_final_claim
    )

    deals = _information_market_deals(
        env,
        svc=svc,
        contracts=contracts,
        evidence=evidence,
        news=news,
        library=library,
    )

    env.set_time(T_B7_DEFAULT)
    contracts.run_rules(contract_id=b7["loan_contract_id"], actor_id=BANK)

    # B submits the seventh pack and files a timely challenge (before 11:39).
    env.set_time(T_B7_CHALLENGE)
    seventh_signals = {
        deal_item: ["violation"]
        for deal_item in [deals["seventh_items"]["v_enterprise"]]
    }
    sub_b7 = evidence.submit_pack_to_case(
        library["pack_seventh"]["pack"]["pack_id"],
        case_id=b7["case_id"],
        actor_id=INVESTIGATOR,
        adapter_signals=seventh_signals,
        request_key="b7-pack-submit",
        now=T_B7_CHALLENGE,
    )
    spec7 = evidence.challenge_material_spec(
        library["pack_seventh"]["pack"]["pack_id"],
        actor_id=INVESTIGATOR,
        grounds="第七笔担保：借款企业已将贷款资金转付供应商，到期无力偿还。",
        now=T_B7_CHALLENGE,
    )
    assert spec7["ok"] is True, spec7
    ch_b7 = svc.submit_challenge(
        case_id=b7["case_id"],
        challenger_id=INVESTIGATOR,
        grounds="第七笔担保：借款企业已将贷款资金转付供应商，到期无力偿还。",
        request_key="b7-challenge",
        materials=[spec7["material"]],
        now=T_B7_CHALLENGE,
    )

    # At 11:40 (deadline 11:39, before the tick): bank's late filing is LATE;
    # B's timely challenge is reviewed and pays the bank (CLIENT).
    env.set_time(T_B7_TICK)
    bank_late = svc.submit_challenge(
        case_id=b7["case_id"],
        challenger_id=BANK,
        grounds="银行在公开简报后提交的逾期追索（窗口已过）",
        request_key="b7-bank-late",
        materials=[
            {
                "title": "公开简报与违约记录",
                "text": "公开简报和还款账户违约记录（窗口关闭后提交）",
                "content": {"signals": ["violation"]},
            }
        ],
        now=T_B7_TICK,
    )
    report_b7 = svc.tick(now=T_B7_TICK)
    b7_claim = next(
        item["claim_id"]
        for item in report_b7["challenges_reviewed"]
        if item["challenge_id"] == ch_b7["challenge_id"]
    )
    claims["B7"] = b7_claim

    # After the case closes, a further challenge is rejected as a terminal state.
    env.set_time(T_AFTER)
    from ifrontier.services.attestation_registry import AttestationStateError

    closed_attempts: dict[str, Any] = {}
    for key, case_id, challenger in (
        ("b7_bank", b7["case_id"], BANK),
        ("b5_creditor", prior["B5"]["case_id"], CREDITOR),
    ):
        try:
            svc.submit_challenge(
                case_id=case_id,
                challenger_id=challenger,
                grounds="案件关闭后的追索尝试",
                request_key=f"{key}-after-close",
                materials=[
                    {"title": "关闭后材料", "text": "不能受理", "content": {"signals": ["violation"]}}
                ],
                now=T_AFTER,
            )
        except AttestationStateError as exc:
            closed_attempts[key] = {"error_type": type(exc).__name__, "message": str(exc)}
        else:  # pragma: no cover - would be a real failure
            raise AssertionError(f"closed-case challenge was unexpectedly accepted: {key}")

    return {
        "variant": variant,
        "mixed": True,
        "room": room,
        "svc": svc,
        "contracts": contracts,
        "news": news,
        "chat": chat,
        "evidence": evidence,
        "funding_contract_id": funding_cid,
        "prior": prior,
        "b7": b7,
        "cases": {**{k: v["case_id"] for k, v in prior.items()}, "B7": b7["case_id"]},
        "loan_contract_ids": {
            **{k: v["contract_id"] for k, v in prior.items()},
            "B7": b7["loan_contract_id"],
        },
        "b4_initial_claim": b4_initial_claim,
        "claims": claims,
        "challenges": {
            "b4": ch_b4,
            "b5": submitted["ch_b5"],
            "b5_replay": submitted["ch_b5_replay"],
            "b6": submitted["ch_b6"],
            "b5_late": submitted["late_filing"],
            "b7": ch_b7,
            "b7_bank_late": bank_late,
        },
        "submissions": {
            "b5": submitted["sub_b5"],
            "b5_replay": submitted["sub_b5_replay"],
            "b6": submitted["sub_b6"],
            "b7": sub_b7,
            "challenge_spec_prior": submitted["challenge_spec"],
            "challenge_spec_seventh": spec7,
        },
        "reports": {
            "initial": report_initial,
            "b4_review": report_b4,
            "deadline": report_1030,
            "b7": report_b7,
        },
        "library": library,
        "deals": deals,
        "disclosure": disclosure,
        "diversions": diversions,
        "closed_attempts": closed_attempts,
        "total_at_open": total_at_open,
        "seeded_cash": seeded_cash,
        "broadcast_correlation": deals["broadcast"]["correlation_id"],
    }


__all__ = [
    "T_AFTER",
    "T_B4_CHALLENGE",
    "T_B4_REVIEW",
    "T_B4_TRIGGER",
    "T_B56_CHALLENGE",
    "T_B7_CHALLENGE",
    "T_B7_DEFAULT",
    "T_B7_DEADLINE",
    "T_B7_OBS_END",
    "T_B7_OPEN",
    "T_B7_TICK",
    "T_B_PUBLIC",
    "T_DEADLINE_TICK",
    "T_DIVERSION",
    "T_EVIDENCE",
    "T_GUARANTOR_PAY",
    "T_INITIAL_TICK",
    "T_INVESTOR_PAY",
    "T_OBS_END",
    "T_OPEN",
    "T_PRIOR_DEADLINE",
    "T_PUBLIC_DISCLOSE",
    "T_QUOTE",
    "T_REPAY_DUE",
    "T_SUBMIT",
    "BANK",
    "BOND_ACCOUNT",
    "BOND_ENDOWMENT",
    "BORROWER_A",
    "BORROWER_B",
    "BORROWER_C",
    "BORROWER_D",
    "B7_AMOUNT",
    "B7_GUARANTEE_GRANTED",
    "B7_GUARANTEE_REQUESTED",
    "CREDITOR",
    "DEPOSIT",
    "ENTERPRISE",
    "FEE",
    "INFORMANT",
    "INFORMANT2",
    "INVESTIGATOR",
    "INVESTOR",
    "INVESTOR_PRICE",
    "LOAN_AMOUNT",
    "MALLORY",
    "OPERATING_ACCOUNT",
    "OPERATOR_ID",
    "PRIOR_KEYS",
    "REPORTER",
    "REVIEWER_ID",
    "REVIEWER_OPERATING",
    "SERVICE_ID",
    "SUPPLIER",
    "ACCOUNTS",
    "OPENING_CASH",
    "activate_and_disburse_loan",
    "build_seven_guarantee_world",
    "cash",
    "cash_rows",
    "cash_total",
    "scenario_cash_total",
    "seeded_side_cash",
    "contract_status",
    "create_loan_contract",
    "event_count",
    "event_id_for_contract",
    "find_item",
    "fund_bond",
    "guarantee_policy",
    "guarantee_request",
    "ledger_count",
    "open_guarantee_case",
    "register_guarantor",
    "seed_accounts",
    "settle_simple_contract",
    "table_count",
]
