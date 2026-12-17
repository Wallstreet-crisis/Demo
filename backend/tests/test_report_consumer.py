"""E · the account report changes a real contract-audit decision.

Production call chain under test::

    POST /contract-agent/audit            (frontend ContractDetailPage, before
                                           signing / activation / forced re-audit)
      -> ContractAgent.audit_contract
         -> contract_funding.funding_fingerprint     (cheap cache key)
         -> contract_funding.assess_contract_funding
            -> account_report.build_account_report   (read-only)
         -> summary / issues / questions / risk_rating

The tests use the real SQLite room DB and the real ContractService (no mocked
transfers), a fixed Bluegold-style funding state, and no network model.  Every
test gets its own room database under ``tmp_path``.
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

from ifrontier.infra.sqlite import contracts as contracts_db
from ifrontier.infra.sqlite import db as db_module
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from ifrontier.infra.sqlite.schema import init_schema
from ifrontier.services import contract_agent as contract_agent_module
from ifrontier.services import contract_funding as contract_funding_module
from ifrontier.services.account_report import build_account_report
from ifrontier.services.contract_agent import ContractAgent
from ifrontier.services.contract_funding import analyze_contract_outflows
from ifrontier.services.contracts import ContractService

# Bluegold project accounts and personal signer actors (same anchors as
# test_bluegold_scenario.py; 1 credit = 10,000 scenario units).
BLUEGOLD = "project:bluegold"
BANK = "project:bank"
LOGISTICS = "project:logistics"
BROKER = "project:broker"
SELLER = "external:seller"
REPAYMENT = "external:repayment"
INITIAL = {
    BLUEGOLD: 620_000.0,
    BANK: 220_000.0,
    LOGISTICS: 0.0,
    BROKER: 100_000.0,
    SELLER: 0.0,
    REPAYMENT: 880_000.0,
}
BLUEGOLD_ACTOR = "user:bluegold"
BANK_ACTOR = "user:bank"
LOGISTICS_ACTOR = "user:logistics"
BROKER_ACTOR = "user:broker"
SELLER_ACTOR = "user:seller"
REPAYMENT_ACTOR = "user:repay"
ACTOR_INITIAL = 10_000.0
ACTORS = (
    BLUEGOLD_ACTOR,
    BANK_ACTOR,
    LOGISTICS_ACTOR,
    BROKER_ACTOR,
    SELLER_ACTOR,
    REPAYMENT_ACTOR,
)

ALICE = "user:alice"
BOB = "user:bob"
CAROL = "user:carol"


# ---------------------------------------------------------------------------
# isolation and no-network model substitute
# ---------------------------------------------------------------------------


@pytest.fixture
def isolated_room(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    rooms_dir = tmp_path / "rooms"

    def _db_path(room_id: str) -> Path:
        room_dir = rooms_dir / room_id
        room_dir.mkdir(parents=True, exist_ok=True)
        return room_dir / "ledger.db"

    monkeypatch.setattr(db_module, "_get_db_path", _db_path)
    room_id = f"e-report-{uuid4().hex[:10]}"
    token = room_id_var.set(room_id)
    init_schema()
    try:
        yield room_id
    finally:
        room_id_var.reset(token)
        close_connection(room_id)


class _NoLlm:
    """Model substitute: contract_agent must work without a configured LLM."""

    @staticmethod
    def for_task(*, task=None, profile=None):
        return None


@pytest.fixture(autouse=True)
def no_network_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    # Never let contract_agent reach a configured runtime model in these tests.
    monkeypatch.setattr(contract_agent_module, "LlmClient", _NoLlm)


# ---------------------------------------------------------------------------
# helpers (real services / real ledger only)
# ---------------------------------------------------------------------------


def _service() -> ContractService:
    return ContractService(SqliteEventStore())


def _cash(account_id: str) -> float:
    return get_snapshot(account_id).cash


def _snapshot(contract_id: str) -> dict:
    """Build the same snapshot the HTTP audit endpoint hands to the agent."""

    record = contracts_db.get_contract_as_dict(contract_id)
    assert record is not None
    snapshot = dict(record)
    try:
        snapshot["terms"] = json.loads(snapshot.get("terms_json") or "{}")
    except Exception:
        snapshot["terms"] = {}
    return snapshot


def _db_state() -> dict:
    """Balances, contracts, ledger and events; excludes the audit cache."""

    conn = get_connection()
    accounts = [
        dict(row)
        for row in conn.execute(
            "SELECT account_id, cash, status, total_valuation FROM accounts "
            "ORDER BY account_id"
        ).fetchall()
    ]
    contracts = [
        dict(row)
        for row in conn.execute(
            "SELECT contract_id, status, rule_state_json, signed_parties_json, terms_json "
            "FROM contracts ORDER BY contract_id"
        ).fetchall()
    ]
    ledger = conn.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(delta), 0) AS delta FROM ledger_entries"
    ).fetchone()
    events = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    return {
        "accounts": accounts,
        "contracts": contracts,
        "ledger_count": int(ledger["n"] or 0),
        "ledger_delta_sum": float(ledger["delta"] or 0.0),
        "event_count": int(events or 0),
    }


def _seed_bluegold_accounts() -> None:
    for account_id, cash in INITIAL.items():
        create_account(account_id, owner_type="user", initial_cash=cash)
    for actor_id in ACTORS:
        create_account(actor_id, owner_type="user", initial_cash=ACTOR_INITIAL)


def _bluegold_closing(
    service: ContractService,
    *,
    bluegold: str = BLUEGOLD,
    bank: str = BANK,
    logistics: str = LOGISTICS,
    broker: str = BROKER,
    seller: str = SELLER,
    signers: tuple[str, ...] = (
        BLUEGOLD_ACTOR,
        BANK_ACTOR,
        LOGISTICS_ACTOR,
        BROKER_ACTOR,
        SELLER_ACTOR,
    ),
    creator: str = BANK_ACTOR,
) -> str:
    """Loan 180k + fees 20k/10k from the bank, as in test_bluegold_scenario.

    ``bluegold``/``bank``/... are the accounts the money moves between;
    ``signers`` are the personal actors that sign.  The default pairing is the
    paper scenario's project-account layout; the strict-auth HTTP test passes
    the player accounts so a claimed token can audit the bank's own balance.
    """

    terms = {
        "rules": [
            {
                "rule_id": "r_loan",
                "schedule": {"type": "once"},
                "condition": {
                    "op": ">=",
                    "left": {
                        "op": "add",
                        "args": [
                            {"var": f"cash:{bluegold}"},
                            {"var": f"cash:{bank}"},
                        ],
                    },
                    "right": 830_000.0,
                },
                "actions": {
                    "transfers": [
                        {
                            "from": bank,
                            "to": bluegold,
                            "asset_type": "CASH",
                            "symbol": "CASH",
                            "quantity": 180_000.0,
                        }
                    ]
                },
            },
            {
                "rule_id": "r_settle",
                "schedule": {"type": "once"},
                "condition": {
                    "op": ">=",
                    "left": {"var": f"cash:{bluegold}"},
                    "right": 800_000.0,
                },
                "actions": {
                    "transfers": [
                        {
                            "from": bluegold,
                            "to": seller,
                            "asset_type": "CASH",
                            "symbol": "CASH",
                            "quantity": 800_000.0,
                        },
                        {
                            "from": bank,
                            "to": logistics,
                            "asset_type": "CASH",
                            "symbol": "CASH",
                            "quantity": 20_000.0,
                        },
                        {
                            "from": bank,
                            "to": broker,
                            "asset_type": "CASH",
                            "symbol": "CASH",
                            "quantity": 10_000.0,
                        },
                    ]
                },
            },
        ]
    }
    contract_id = service.create_contract(
        kind="RULES",
        title="bluegold closing",
        terms=terms,
        parties=list(signers),
        required_signers=list(signers),
        actor_id=creator,
    )
    for signer in signers:
        service.sign_contract(contract_id=contract_id, signer=signer)
    service.activate_contract(contract_id=contract_id, actor_id=creator)
    return contract_id


def _extra_fee_quote(service: ContractService) -> str:
    """A confirmed 20,000 bank payment (signed, not yet activated/executed)."""

    terms = {
        "rules": [
            {
                "rule_id": "r_fee",
                "schedule": {"type": "once"},
                "condition": True,
                "actions": {
                    "transfers": [
                        {
                            "from": BANK,
                            "to": LOGISTICS,
                            "asset_type": "CASH",
                            "symbol": "CASH",
                            "quantity": 20_000.0,
                        }
                    ]
                },
            }
        ]
    }
    contract_id = service.create_contract(
        kind="RULES",
        title="追加物流费用 2 万",
        terms=terms,
        parties=[BANK_ACTOR, LOGISTICS_ACTOR],
        required_signers=[BANK_ACTOR, LOGISTICS_ACTOR],
        actor_id=BANK_ACTOR,
    )
    service.sign_contract(contract_id=contract_id, signer=BANK_ACTOR)
    service.sign_contract(contract_id=contract_id, signer=LOGISTICS_ACTOR)
    assert contracts_db.get_contract(contract_id).status == "SIGNED"
    return contract_id


def _confirmed_inflow(service: ContractService, *, amount: float = 20_000.0) -> str:
    """A real settled inflow to the bank, changing confirmed cash."""

    contract_id = service.create_contract(
        kind="CUSTOM",
        title="次日回款 2 万",
        terms={
            "transfers": [
                {
                    "from": REPAYMENT,
                    "to": BANK,
                    "asset_type": "CASH",
                    "symbol": "CASH",
                    "quantity": float(amount),
                }
            ]
        },
        # The external repayment account is the payer; it signs as its own
        # controller while the personal actor remains the creating party.
        parties=[REPAYMENT_ACTOR, BANK_ACTOR, REPAYMENT],
        required_signers=[REPAYMENT_ACTOR, REPAYMENT],
        actor_id=REPAYMENT_ACTOR,
    )
    service.sign_contract(contract_id=contract_id, signer=REPAYMENT_ACTOR)
    service.sign_contract(contract_id=contract_id, signer=REPAYMENT)
    service.activate_contract(contract_id=contract_id, actor_id=REPAYMENT_ACTOR)
    service.settle_contract(contract_id=contract_id, actor_id=REPAYMENT_ACTOR)
    assert contracts_db.get_contract(contract_id).status == "SETTLED"
    return contract_id


# ---------------------------------------------------------------------------
# 1. Bluegold: 22万 - 18万 - 2万 - 1万 = 1万, then a 2万 expense -> 1万 gap
# ---------------------------------------------------------------------------


def test_bluegold_audit_reports_one_wan_gap_and_changes_with_confirmed_cash(
    isolated_room: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_bluegold_accounts()
    service = _service()
    closing = _bluegold_closing(service)
    service.run_rules(contract_id=closing, actor_id=BANK_ACTOR)

    # The real settled contract leaves the bank with 10,000 credits.
    assert _cash(BANK) == pytest.approx(10_000.0)
    assert _cash(LOGISTICS) == pytest.approx(20_000.0)
    assert _cash(BROKER) == pytest.approx(110_000.0)
    assert _cash(SELLER) == pytest.approx(800_000.0)

    # The extra 20,000 confirmed expense: both parties signed, awaiting activation.
    quote = _extra_fee_quote(service)

    report_calls: list[dict] = []
    real_build = contract_funding_module.build_account_report

    def _spy(*args, **kwargs):
        report_calls.append({"args": args, "kwargs": kwargs})
        return real_build(*args, **kwargs)

    monkeypatch.setattr(contract_funding_module, "build_account_report", _spy)

    agent = ContractAgent()
    quote_snapshot = _snapshot(quote)
    state_before_audit = _db_state()

    first = agent.audit_contract(
        actor_id=BANK,
        contract_id=quote,
        contract_snapshot=quote_snapshot,
        force=False,
    )

    # Exactly one full report for the first audit.
    assert len(report_calls) == 1

    # The secretary's audit names the 10,000 gap and where it comes from.
    joined_issues = "\n".join(first.issues)
    assert first.risk_rating == "HIGH"
    assert "资金缺口" in joined_issues
    assert "10,000.00" in joined_issues
    assert "20,000.00" in joined_issues
    assert "缺口来源" in joined_issues
    # The source is traceable to the real settled outflows (18万/2万/1万).
    assert "180,000.00" in joined_issues
    assert "缺口" in first.summary and "10,000.00" in first.summary
    assert "20,000.00" in first.summary
    assert "来源" in first.summary
    assert any("请先补充资金" in q for q in first.questions)

    # Unknown obligations / guarantees and the missing lock model are explicit.
    assert "未知义务" in joined_issues
    assert "unknown" in joined_issues
    assert "当作 0" in joined_issues or "不是零" in joined_issues
    assert "无锁资模型" in joined_issues
    assert "reserved=null" in joined_issues
    assert "挂单" in joined_issues  # open-order intentions are not treated as locks

    # Read-only: audit changed no balance, contract, ledger or event.
    assert _db_state() == state_before_audit
    assert _cash(BANK) == pytest.approx(10_000.0)
    assert contracts_db.get_contract(quote).status == "SIGNED"

    # The report itself says exactly what the audit claims.
    report = build_account_report(BANK)
    assert report["cash"]["balance"] == pytest.approx(10_000.0)
    assert report["cash"]["available"]["amount"] == pytest.approx(10_000.0)
    assert report["cash"]["available"]["modeled"] is False
    assert report["cash"]["available"]["reserved"] is None
    assert report["obligations"]["status"] == "unknown"
    assert report["guarantees"]["status"] == "unknown"
    assert report["net_worth"]["status"] == "unknown"
    assert report["bankruptcy_screen"]["status"] == "indeterminate"
    assert report["current_status"] == "ACTIVE"
    warning_codes = {w["code"] for w in report["warnings"]}
    assert "net_worth_unknown" in warning_codes
    assert warning_codes & {"unmodeled_reservation_markers", "no_reservation_model"}

    # Unchanged funds: cached audit is reused, no full report recomputed.
    repeat = agent.audit_contract(
        actor_id=BANK,
        contract_id=quote,
        contract_snapshot=quote_snapshot,
        force=False,
    )
    assert repeat.audit_id == first.audit_id
    assert len(report_calls) == 1

    # Confirmed cash changes: a real settled +20,000 inflow.  The same quote
    # and the same audit path now reach a different verdict (cache invalidated
    # by the funding fingerprint, not by force=True).
    _confirmed_inflow(service, amount=20_000.0)
    assert _cash(BANK) == pytest.approx(30_000.0)
    state_before_second_audit = _db_state()

    second = agent.audit_contract(
        actor_id=BANK,
        contract_id=quote,
        contract_snapshot=quote_snapshot,
        force=False,
    )

    assert len(report_calls) == 2
    assert second.audit_id != first.audit_id
    assert second.risk_rating == "MEDIUM"
    second_issues = "\n".join(second.issues)
    assert "资金缺口" not in second_issues
    assert "30,000.00" in second_issues and "20,000.00" in second_issues
    assert "覆盖" in second.summary
    assert "未知义务" in second_issues and "无锁资模型" in second_issues
    assert _db_state() == state_before_second_audit
    assert contracts_db.get_contract(quote).status == "SIGNED"


# ---------------------------------------------------------------------------
# 2. Read-only audit; a later confirmed payment changes the verdict; the
#    write path still re-checks the ledger and never trusts the old audit.
# ---------------------------------------------------------------------------


def test_audit_is_read_only_and_settlement_rechecks_the_ledger(
    isolated_room: str,
) -> None:
    create_account(ALICE, owner_type="user", initial_cash=50_000.0)
    create_account(BOB, owner_type="user", initial_cash=100_000.0)
    create_account(CAROL, owner_type="user", initial_cash=100_000.0)
    service = _service()
    agent = ContractAgent()

    # Alice's 40,000 payment to Carol requires 90% fill; currently affordable.
    quote = service.create_contract(
        kind="CUSTOM",
        title="alice pays carol 40k",
        terms={
            "transfers": [
                {
                    "from": ALICE,
                    "to": CAROL,
                    "asset_type": "CASH",
                    "symbol": "CASH",
                    "quantity": 40_000.0,
                }
            ],
            "default_policy": {
                "kind": "DEFAULT_PARTIAL_FILL",
                "params": {"min_fill_ratio": 0.9, "penalty_bps": 0},
            },
        },
        parties=[ALICE, CAROL],
        required_signers=[ALICE, CAROL],
        actor_id=ALICE,
    )
    service.sign_contract(contract_id=quote, signer=ALICE)
    service.sign_contract(contract_id=quote, signer=CAROL)
    service.activate_contract(contract_id=quote, actor_id=ALICE)
    assert contracts_db.get_contract(quote).status == "ACTIVE"

    state_before_audit = _db_state()
    first = agent.audit_contract(
        actor_id=ALICE,
        contract_id=quote,
        contract_snapshot=_snapshot(quote),
        force=False,
    )

    # Cash covers the known 40,000 requirement, but the audit is not "LOW":
    # unknown obligations and the missing lock model are explicit.
    assert first.risk_rating == "MEDIUM"
    first_issues = "\n".join(first.issues)
    assert "资金缺口" not in first_issues
    assert "50,000.00" in first_issues and "40,000.00" in first_issues
    assert "未知义务" in first_issues
    assert "无锁资模型" in first_issues
    assert "覆盖" in first.summary
    assert _db_state() == state_before_audit

    repeat = agent.audit_contract(
        actor_id=ALICE,
        contract_id=quote,
        contract_snapshot=_snapshot(quote),
        force=False,
    )
    assert repeat.audit_id == first.audit_id
    assert _db_state() == state_before_audit

    # A different contract pays 30,000 out of Alice's account first.
    drain = service.create_contract(
        kind="CUSTOM",
        title="alice pays bob 30k",
        terms={
            "transfers": [
                {
                    "from": ALICE,
                    "to": BOB,
                    "asset_type": "CASH",
                    "symbol": "CASH",
                    "quantity": 30_000.0,
                }
            ]
        },
        parties=[ALICE, BOB],
        required_signers=[ALICE, BOB],
        actor_id=ALICE,
    )
    service.sign_contract(contract_id=drain, signer=ALICE)
    service.sign_contract(contract_id=drain, signer=BOB)
    service.activate_contract(contract_id=drain, actor_id=ALICE)
    service.settle_contract(contract_id=drain, actor_id=ALICE)

    assert _cash(ALICE) == pytest.approx(20_000.0)
    assert _cash(BOB) == pytest.approx(130_000.0)

    # Same quote, same audit call; only confirmed cash changed.  The cached
    # "sufficient" audit must not be returned.
    second = agent.audit_contract(
        actor_id=ALICE,
        contract_id=quote,
        contract_snapshot=_snapshot(quote),
        force=False,
    )
    assert second.audit_id != first.audit_id
    assert second.risk_rating == "HIGH"
    second_issues = "\n".join(second.issues)
    assert "资金缺口" in second_issues
    assert "20,000.00" in second_issues and "40,000.00" in second_issues
    assert "缺口来源" in second_issues
    # The 30k payment to Bob is a real confirmed outflow in the trail.
    assert "30,000.00" in second_issues
    assert "缺口" in second.summary

    # The read-only audit did not reserve anything.  Writing (settlement)
    # re-checks the fresh ledger: Alice has 20k of the 40k requirement, the
    # 90% minimum fill is missed, so nothing is paid and the contract defaults.
    state_before_settle = _db_state()
    service.settle_contract(contract_id=quote, actor_id=ALICE)

    contract_after = contracts_db.get_contract(quote)
    assert contract_after.status == "DEFAULTED"
    assert _cash(ALICE) == pytest.approx(20_000.0)
    assert _cash(CAROL) == pytest.approx(100_000.0)
    after_settle = _db_state()
    assert after_settle != state_before_settle
    assert after_settle["ledger_count"] == state_before_settle["ledger_count"]

    # Re-auditing the now terminal contract no longer re-adds the old
    # requirement (the frontend re-audits after execution).
    terminal_audit = agent.audit_contract(
        actor_id=ALICE,
        contract_id=quote,
        contract_snapshot=_snapshot(quote),
        force=False,
    )
    assert terminal_audit.risk_rating == "LOW"
    terminal_issues = "\n".join(terminal_audit.issues)
    assert "资金缺口" not in terminal_issues
    assert "已终结" in terminal_issues
    assert "20,000.00" in terminal_audit.summary  # still shows available cash


# ---------------------------------------------------------------------------
# 3. Unknown stays unknown: conditional rules and an unreadable report are
#    never treated as zero, and victory/bankruptcy state is not redefined.
# ---------------------------------------------------------------------------


def test_unknown_terms_and_missing_report_are_not_zero(isolated_room: str) -> None:
    create_account(ALICE, owner_type="user", initial_cash=100_000.0)
    create_account(BOB, owner_type="user", initial_cash=100_000.0)
    service = _service()

    # The payment only runs if BLUEGOLD trades at >= 1,000,000; the condition
    # is a generic rule expression, so the audit must not statically guess.
    conditional = service.create_contract(
        kind="RULES",
        title="conditional 50k payment",
        terms={
            "rules": [
                {
                    "rule_id": "r_big",
                    "schedule": {"type": "once"},
                    "condition": {
                        "op": ">=",
                        "left": {"var": "price:BLUEGOLD"},
                        "right": 1_000_000.0,
                    },
                    "actions": {
                        "transfers": [
                            {
                                "from": ALICE,
                                "to": BOB,
                                "asset_type": "CASH",
                                "symbol": "CASH",
                                "quantity": 50_000.0,
                            }
                        ]
                    },
                }
            ]
        },
        parties=[ALICE, BOB],
        required_signers=[ALICE, BOB],
        actor_id=ALICE,
    )
    service.sign_contract(contract_id=conditional, signer=ALICE)
    service.sign_contract(contract_id=conditional, signer=BOB)
    service.activate_contract(contract_id=conditional, actor_id=ALICE)

    state_before = _db_state()
    agent = ContractAgent()
    audit = agent.audit_contract(
        actor_id=ALICE,
        contract_id=conditional,
        contract_snapshot=_snapshot(conditional),
        force=False,
    )

    issues = "\n".join(audit.issues)
    assert audit.risk_rating == "MEDIUM"
    assert "现金需求未知" in issues
    assert "条件" in issues or "condition" in issues
    assert "未计入确定现金支出" in issues
    assert "不按 0" in " ".join(audit.issues) or "不是 0" in issues
    assert "资金缺口" not in issues  # no fabricated shortfall
    assert "100,000.00" in audit.summary
    assert "无法静态确定" in audit.summary and "unknown" in audit.summary
    assert "未知义务" in issues and "无锁资模型" in issues
    assert _db_state() == state_before
    # Victory/bankruptcy is not redefined: status and stored valuation untouched.
    assert get_snapshot(ALICE).status == "ACTIVE"
    report = build_account_report(ALICE)
    assert report["bankruptcy_screen"]["status"] == "indeterminate"
    assert report["current_status"] == "ACTIVE"

    # An actor with no readable account report cannot be given a fabricated
    # available cash or a fake gap.
    missing = agent.audit_contract(
        actor_id="user:ghost",
        contract_id=conditional,
        contract_snapshot=_snapshot(conditional),
        force=False,
    )
    missing_issues = "\n".join(missing.issues)
    assert missing.risk_rating == "MEDIUM"
    assert "资金核验不可用" in missing_issues
    assert "不能确认可用现金（不是 0）" in missing_issues
    assert "资金缺口" not in missing_issues
    assert "不能确认可用现金（不是 0）" in missing.summary
    # No account row was created for the ghost actor.
    conn = get_connection()
    assert (
        conn.execute(
            "SELECT 1 FROM accounts WHERE account_id = ?", ("user:ghost",)
        ).fetchone()
        is None
    )


# ---------------------------------------------------------------------------
# 4. Model path: the compact funding evidence reaches the auditor model, but
#    the model cannot downgrade a known gap.
# ---------------------------------------------------------------------------


class _FakeAuditLlm:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    @staticmethod
    def for_task(*, task=None, profile=None):
        return _FAKE_LLM

    def chat_completions(
        self, *, system: str, user: str, temperature: float = 0.2, max_tokens: int = 800
    ) -> dict:
        self.calls.append({"system": system, "user": user})
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "audit_id": "fake-audit-id",
                                "contract_id": "ignored",
                                "summary": "模型摘要：看起来可以签署。",
                                "issues": ["模型提示：注意对手方履约能力。"],
                                "questions": ["模型问题：是否已确认对手方身份？"],
                                "risk_rating": "LOW",
                            },
                            ensure_ascii=False,
                        )
                    }
                }
            ]
        }


_FAKE_LLM = _FakeAuditLlm()


def test_llm_audit_receives_compact_funding_evidence_and_keeps_gap(
    isolated_room: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    create_account(ALICE, owner_type="user", initial_cash=10_000.0)
    create_account(BOB, owner_type="user", initial_cash=0.0)
    service = _service()

    quote = service.create_contract(
        kind="CUSTOM",
        title="alice pays bob 20k",
        terms={
            "transfers": [
                {
                    "from": ALICE,
                    "to": BOB,
                    "asset_type": "CASH",
                    "symbol": "CASH",
                    "quantity": 20_000.0,
                }
            ]
        },
        parties=[ALICE, BOB],
        required_signers=[ALICE],
        actor_id=ALICE,
    )
    service.sign_contract(contract_id=quote, signer=ALICE)
    assert contracts_db.get_contract(quote).status == "SIGNED"

    _FAKE_LLM.calls.clear()
    monkeypatch.setattr(contract_agent_module, "LlmClient", _FakeAuditLlm)

    agent = ContractAgent()
    audit = agent.audit_contract(
        actor_id=ALICE,
        contract_id=quote,
        contract_snapshot=_snapshot(quote),
        force=True,
    )

    # The model said LOW, but the known 10,000 gap keeps HIGH and stays in text.
    assert audit.risk_rating == "HIGH"
    issues = "\n".join(audit.issues)
    assert "资金缺口" in issues
    assert "10,000.00" in issues and "20,000.00" in issues
    assert "模型提示：注意对手方履约能力。" in audit.issues
    assert "模型问题：是否已确认对手方身份？" in audit.questions
    assert "缺口" in audit.summary and "模型摘要：看起来可以签署。" in audit.summary

    # The auditor model received compact funding evidence, not the full report.
    assert len(_FAKE_LLM.calls) == 1
    prompt = _FAKE_LLM.calls[0]["user"]
    assert "funding_evidence_json" in prompt
    assert "available_cash" in prompt and "shortfall" in prompt
    assert "10000.0" in prompt and "20000.0" in prompt
    assert "unknown" in prompt and "reserved" in prompt
    # Full report internals are deliberately absent from the evidence payload.
    assert '"positions"' not in prompt
    assert '"ledger_entries"' not in prompt
    assert '"asset_side"' not in prompt
    assert audit.contract_id == quote


class _BrokenAuditLlm:
    def __init__(self) -> None:
        self.calls = 0

    @staticmethod
    def for_task(*, task=None, profile=None):
        return _BROKEN_LLM

    def chat_completions(self, **kwargs) -> dict:
        self.calls += 1
        raise RuntimeError("model offline")


_BROKEN_LLM = _BrokenAuditLlm()


def test_llm_failure_falls_back_to_deterministic_funding(
    isolated_room: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    create_account(ALICE, owner_type="user", initial_cash=10_000.0)
    create_account(BOB, owner_type="user", initial_cash=0.0)
    service = _service()
    quote = service.create_contract(
        kind="CUSTOM",
        title="alice pays bob 20k",
        terms={
            "transfers": [
                {
                    "from": ALICE,
                    "to": BOB,
                    "asset_type": "CASH",
                    "symbol": "CASH",
                    "quantity": 20_000.0,
                }
            ]
        },
        parties=[ALICE, BOB],
        required_signers=[ALICE],
        actor_id=ALICE,
    )
    service.sign_contract(contract_id=quote, signer=ALICE)

    _BROKEN_LLM.calls = 0
    monkeypatch.setattr(contract_agent_module, "LlmClient", _BrokenAuditLlm)
    agent = ContractAgent()
    audit = agent.audit_contract(
        actor_id=ALICE,
        contract_id=quote,
        contract_snapshot=_snapshot(quote),
        force=True,
    )

    assert _BROKEN_LLM.calls == 1
    assert audit.risk_rating == "HIGH"
    joined = "\n".join(audit.issues)
    assert "资金缺口" in joined
    assert "10,000.00" in joined and "20,000.00" in joined
    assert "审计模型调用/解析失败" in audit.summary
    # The failed-model fallback is not cached, so a later audit can retry.
    assert agent.get_context(actor_id=ALICE) == {}


# ---------------------------------------------------------------------------
# 5. Production HTTP entry point under strict auth (the default deployment
#    mode): bank-as-player projection of the Bluegold 22万 -> 1万 state, then
#    a 2万 quote audited through POST /contract-agent/audit.
# ---------------------------------------------------------------------------


def test_strict_auth_http_audit_returns_bluegold_gap(
    isolated_room: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    from ifrontier.app import api as api_module
    from ifrontier.app import room_engine
    from ifrontier.app.main import app
    from ifrontier.services import auth as auth_service

    # Strict auth, as in production; every request below carries a real
    # claimed token for its own actor, and the unauthenticated probe is 401.
    monkeypatch.setenv("IF_AUTH_REQUIRED", "1")
    monkeypatch.setenv("IF_AUTH_SECRET", f"e-report-http-{uuid4().hex}")
    monkeypatch.delenv("IF_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("IF_AUTH_TTL_SECONDS", raising=False)
    monkeypatch.delenv("IF_GAME_TIME_ENABLED", raising=False)
    assert auth_service.auth_required() is True

    # Keep the HTTP middleware from starting a real room engine/schedulers.
    monkeypatch.setattr(room_engine.room_manager, "is_room_active", lambda rid: True)
    monkeypatch.setattr(room_engine.room_manager, "get_room_engine", lambda rid: None)
    monkeypatch.setattr(
        api_module._commonbot_emergency_runner, "maybe_react", lambda **kw: []
    )

    # Bank-as-player projection: the 22万 budget lives on the player account
    # so a real claimed token can audit it under strict auth (``project:``
    # identities are reserved and cannot be claimed).  Test 1 above covers the
    # exact project-account layout at the service entry.
    bluegold_actor = "user:bluegold"
    bank_actor = "user:bank"
    logistics_actor = "user:logistics"
    broker_actor = "user:broker"
    seller_actor = "user:seller"
    create_account(bluegold_actor, owner_type="user", initial_cash=620_000.0)
    create_account(bank_actor, owner_type="user", initial_cash=220_000.0)
    create_account(logistics_actor, owner_type="user", initial_cash=0.0)
    create_account(broker_actor, owner_type="user", initial_cash=100_000.0)
    create_account(seller_actor, owner_type="user", initial_cash=10_000.0)
    create_account("external:seller", owner_type="user", initial_cash=0.0)

    service = _service()
    closing = _bluegold_closing(
        service,
        bluegold=bluegold_actor,
        bank=bank_actor,
        logistics=logistics_actor,
        broker=broker_actor,
        seller="external:seller",
        signers=(
            bluegold_actor,
            bank_actor,
            logistics_actor,
            broker_actor,
            seller_actor,
        ),
        creator=bank_actor,
    )
    service.run_rules(contract_id=closing, actor_id=bank_actor)
    assert _cash(bank_actor) == pytest.approx(10_000.0)
    assert _cash(logistics_actor) == pytest.approx(20_000.0)
    assert _cash(broker_actor) == pytest.approx(110_000.0)
    assert _cash("external:seller") == pytest.approx(800_000.0)

    room = room_id_var.get()
    client = TestClient(app)

    def _claim(actor: str) -> dict[str, str]:
        resp = client.post(
            "/auth/claim",
            json={"actor_id": actor},
            headers={"X-Room-Id": room},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["actor_id"] == actor
        return {"X-Room-Id": room, "X-Player-Token": resp.json()["token"]}

    bank_headers = _claim(bank_actor)
    logistics_headers = _claim(logistics_actor)

    terms = {
        "rules": [
            {
                "rule_id": "r_fee",
                "schedule": {"type": "once"},
                "condition": True,
                "actions": {
                    "transfers": [
                        {
                            "from": bank_actor,
                            "to": logistics_actor,
                            "asset_type": "CASH",
                            "symbol": "CASH",
                            "quantity": 20_000.0,
                        }
                    ]
                },
            }
        ]
    }
    created = client.post(
        "/contracts/create",
        headers=bank_headers,
        json={
            "actor_id": bank_actor,
            "kind": "RULES",
            "title": "追加物流费用 2 万",
            "terms": terms,
            "parties": [bank_actor, logistics_actor],
            "required_signers": [bank_actor, logistics_actor],
        },
    )
    assert created.status_code == 200, created.text
    contract_id = created.json()["contract_id"]
    for signer, headers in (
        (bank_actor, bank_headers),
        (logistics_actor, logistics_headers),
    ):
        signed = client.post(
            f"/contracts/{contract_id}/sign",
            headers=headers,
            json={"signer": signer},
        )
        assert signed.status_code == 200, signed.text
    assert contracts_db.get_contract(contract_id).status == "SIGNED"

    # Unauthenticated audit is rejected (strict default), with no side effect.
    unauth = client.post(
        "/contract-agent/audit",
        headers={"X-Room-Id": room},
        json={"actor_id": bank_actor, "contract_id": contract_id, "force": True},
    )
    assert unauth.status_code == 401

    state_before = _db_state()
    audited = client.post(
        "/contract-agent/audit",
        headers=bank_headers,
        json={"actor_id": bank_actor, "contract_id": contract_id, "force": True},
    )
    assert audited.status_code == 200, audited.text
    body = audited.json()
    assert body["risk_rating"] == "HIGH"
    joined = "\n".join(body["issues"])
    assert "资金缺口" in joined
    assert "10,000.00" in joined and "20,000.00" in joined
    # The 22万 -> 18万 loan + 2万 + 1万 fees trail is visible as the source.
    assert "180,000.00" in joined
    assert "缺口" in body["summary"]
    assert "无锁资模型" in joined
    # The HTTP audit is read-only for money/contracts.
    assert _db_state() == state_before
    assert _cash(bank_actor) == pytest.approx(10_000.0)
    assert contracts_db.get_contract(contract_id).status == "SIGNED"


# ---------------------------------------------------------------------------
# 6. Unit-level adapter checks: what is counted as known vs unknown.
# ---------------------------------------------------------------------------


def test_outflow_analysis_counts_only_static_unconditional_cash() -> None:
    snapshot = {
        "status": "SIGNED",
        "terms": {
            "transfers": [
                {
                    "from": "user:a",
                    "to": "user:b",
                    "asset_type": "CASH",
                    "symbol": "CASH",
                    "quantity": 12_000,
                },
                {
                    "from": "user:b",
                    "to": "user:a",
                    "asset_type": "CASH",
                    "symbol": "CASH",
                    "quantity": 3_000,
                },
            ],
            "rules": [
                {
                    "rule_id": "r_now",
                    "schedule": {"type": "once"},
                    "condition": True,
                    "actions": {
                        "transfers": [
                            {
                                "from": "user:a",
                                "to": "user:b",
                                "asset_type": "CASH",
                                "symbol": "CASH",
                                "quantity": 5_000,
                            }
                        ]
                    },
                },
                {
                    "rule_id": "r_maybe",
                    "schedule": {"type": "once"},
                    "condition": {"op": ">", "left": {"var": "price:BLUEGOLD"}, "right": 1},
                    "actions": {
                        "transfers": [
                            {
                                "from": "user:a",
                                "to": "user:b",
                                "asset_type": "CASH",
                                "symbol": "CASH",
                                "quantity": 7_000,
                            }
                        ]
                    },
                },
            ],
        },
    }
    analysis = analyze_contract_outflows(actor_id="user:a", contract_snapshot=snapshot)
    assert analysis.known_cash_outflow == pytest.approx(17_000.0)
    assert analysis.actor_cash_inflow == pytest.approx(3_000.0)
    assert analysis.requirement_complete is False
    assert any("r_maybe" in reason for reason in analysis.unknown_reasons)

    # A once rule the actor already executed is not counted again.
    executed = dict(snapshot)
    executed["rule_state_json"] = json.dumps({"r_now": {"runs": 1}})
    analysis2 = analyze_contract_outflows(actor_id="user:a", contract_snapshot=executed)
    assert analysis2.known_cash_outflow == pytest.approx(12_000.0)

    # A terminal contract has no future payment due.
    settled = dict(snapshot)
    settled["status"] = "SETTLED"
    analysis3 = analyze_contract_outflows(actor_id="user:a", contract_snapshot=settled)
    assert analysis3.known_cash_outflow == 0.0
    assert analysis3.terminal is True
