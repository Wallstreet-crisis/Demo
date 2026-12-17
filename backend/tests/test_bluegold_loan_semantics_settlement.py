"""Bluegold independent-loan semantics, paths 6-8 (设计13 §3/§5, 设计15 §二.A-C).

Companion to `test_bluegold_loan_semantics.py` (paths 1-5 and shared real-room
helpers).  This file covers:

* path 6: unrelated cash / already-arrived cash spent before repayment, and
  observer-scoped condition read redaction;
* path 7: borrower/bank bankruptcy or restriction (project vs personal accounts);
* path 8: loan vs designated-inflow condition mismatch worlds and empty
  repayment ledgers.

No direct DB mutation; every transfer is a lawful signed contract settlement.
The single xfail case records a known authorization boundary that needs a
product or api/contracts decision (out of the P2 write scope).
"""

from __future__ import annotations

import json

import pytest

from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.services.bluegold import (
    OLD_PROJECT_ACCOUNT,
    PROJECT_ACCOUNTS,
    PUBLIC_NEXT_DAY_SUCCESS,
    PUBLIC_RESULT_SUCCESS,
    REPAYMENT_ACCOUNT,
    SELLER_ACCOUNT,
    credits,
)
from ifrontier.services.contracts import ContractService
from ifrontier.services.economic_explain import explain_contract_execution
from test_bluegold_playthrough import (
    D3_12,
    DEADLINE,
    _assert_absent,
    _assert_balances,
    _b1_expected_final,
    _contract,
    _event_count,
    _inbox_text,
    _ledger_count,
    _legal_transfer,
    _public_text,
    _chronicle_text,
    _run,
    _sign_activate,
    env,
)
from test_bluegold_loan_semantics import (
    FEE,
    INFLOW,
    LOAN,
    REPAY,
    SELLER,
    _all_ledger,
    _assert_failure_history,
    _cash_at,
    _comparison_for,
    _comparison_in,
    _crash_next_day,
    _disburse_loan,
    _http_payload,
    _http_rule_event,
    _independent_closing,
    _independent_contracts,
    _inflow_id,
    _ledger_for,
    _one_rule_payload,
    _read_for,
    _read_value,
    _rule_payloads,
    _sign_activate_repayment,
    _status_at,
)


# ---------------------------------------------------------------------------
# Path 6: unrelated cash / conditions read values and redaction
# ---------------------------------------------------------------------------


def test_unrelated_cash_does_not_trigger_repayment_and_checks_are_redacted(env):
    room = env.room
    contracts = _independent_closing(env, room)
    loan_id = contracts["loan"]["contract_id"]
    repay_id = contracts["repayment"]["contract_id"]
    inflow_id = _inflow_id()
    _legal_transfer(
        env,
        room,
        from_account=REPAYMENT_ACCOUNT,
        to_account=PROJECT_ACCOUNTS["bluegold"],
        amount=INFLOW,
        actor="user:bank",
        title="unrelated cash, not the designated inflow contract",
    )
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bluegold"]) == INFLOW
    ledger_before = _ledger_count(env, room)

    _run(env, room, repay_id)
    raw = _one_rule_payload(env, room, repay_id, "r_repay")
    assert raw["executed"] is False and raw["reason"] == "condition false"
    assert _read_for(raw, f"contract.status:{loan_id}")["value"] == "SETTLED"
    assert _read_for(raw, f"contract.status:{inflow_id}")["value"] == "DRAFT"
    assert _read_for(raw, "cash:project:bluegold")["value"] == INFLOW
    assert _contract(env, room, repay_id)["status"] == "ACTIVE"
    assert _contract(env, room, repay_id)["rule_state"] == {}
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bluegold"]) == INFLOW
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bank"]) == credits(1)
    assert _ledger_count(env, room) == ledger_before

    # HTTP rule_events: parties see the outcome; only the account controller
    # sees its own cash reading, and only the inflow's party could see its status.
    bg_payload = _http_payload(env, room, repay_id, "user:bluegold")
    bank_payload = _http_payload(env, room, repay_id, "user:bank")
    assert bg_payload["executed"] is False
    assert _read_for(bg_payload, "cash:project:bluegold")["value"] == INFLOW
    assert _read_for(bg_payload, f"contract.status:{loan_id}")["value"] == "SETTLED"
    bg_inflow_read = _read_for(bg_payload, f"contract.status:{inflow_id}")
    assert bg_inflow_read["value"] is None
    assert bg_inflow_read["value_status"] == "insufficient_permission"
    assert _comparison_for(bg_payload, "cash:project:bluegold")["result"] is True
    assert _comparison_for(bg_payload, f"contract.status:{inflow_id}")["result"] is None
    assert _read_for(bank_payload, "cash:project:bluegold")["value"] is None
    assert _read_for(bank_payload, f"contract.status:{inflow_id}")["value"] is None
    assert _read_for(bank_payload, f"contract.status:{loan_id}")["value"] == "SETTLED"
    assert _comparison_for(bank_payload, "cash:project:bluegold")["result"] is None
    assert _comparison_for(bank_payload, f"contract.status:{inflow_id}")["result"] is None
    assert _comparison_for(bank_payload, f"contract.status:{loan_id}")["result"] is True
    for actor in ("user:logistics", "user:observer"):
        assert _http_rule_event(env, room, repay_id, actor).status_code == 403

    # The explanation endpoint follows the same observer-scoped redaction and
    # never claims money arrived or the debt was repaid.
    ex_bg = explain_contract_execution(repay_id, observer="user:bluegold")
    ex_bank = explain_contract_execution(repay_id, observer="user:bank")
    ex_observer = explain_contract_execution(repay_id, observer="user:observer")
    assert ex_bg["status"] == "ok" and ex_bg["condition"]["result"] is False
    assert ex_bg["execution"]["executed"] is False and ex_bg["execution"]["reason"] == "condition false"
    assert ex_bg["actual"]["cash_total"] == 0
    assert ex_bg["claims"]["can_claim_money_arrived"] is False
    assert ex_bg["condition"]["redacted"] is True
    assert ex_bg["condition"]["permission"] == "insufficient_permission"
    assert _read_value(ex_bg["condition"]["recorded_reads"], "cash:project:bluegold")["value"] == INFLOW
    assert _read_value(ex_bg["condition"]["recorded_reads"], f"contract.status:{inflow_id}")["value"] is None
    assert _read_value(ex_bg["condition"]["recorded_reads"], f"contract.status:{loan_id}")["value"] == "SETTLED"
    assert ex_bank["status"] == "ok" and ex_bank["condition"]["result"] is False
    assert _read_value(ex_bank["condition"]["recorded_reads"], "cash:project:bluegold")["value"] is None
    assert _read_value(ex_bank["condition"]["recorded_reads"], f"contract.status:{inflow_id}")["value"] is None
    assert _read_value(ex_bank["condition"]["recorded_reads"], f"contract.status:{loan_id}")["value"] == "SETTLED"
    assert ex_bank["condition"]["redacted"] is True
    assert ex_observer["status"] == "denied"
    assert "880000" not in json.dumps(ex_observer, ensure_ascii=False)

    # No public history claims arrival/repayment while the designated inflow
    # contract is still DRAFT.
    pre_public = _public_text(env, room) + "\n" + _chronicle_text(env, room)
    _assert_absent(pre_public, ("已按约清偿", "已清偿", "经营回款到账"), "unrelated cash pre-nextday")


def test_fully_drained_external_inflow_payer_finalizes_failed_inflow_without_defaulting(env):
    room = env.room
    contracts = _independent_closing(env, room)
    repay_id = contracts["repayment"]["contract_id"]
    inflow_id = _inflow_id()
    _legal_transfer(
        env,
        room,
        from_account=REPAYMENT_ACCOUNT,
        to_account=PROJECT_ACCOUNTS["bluegold"],
        amount=INFLOW,
        actor="user:bank",
        title="fully draining the designated inflow payer",
    )
    assert _status_at(env, room, REPAYMENT_ACCOUNT) == "BANKRUPT"
    env.set_time(D3_12)
    # The contract layer refuses the read-only external payer; next_day must
    # treat this as "the designated inflow did not happen", not as a 400 and
    # not as an economic DEFAULTED contract.
    final = env.next_day(room)
    assert final["phase"] == "finalized"
    assert final["outcome"]["project_succeeded"] is True
    assert final["outcome"]["seller_received"] == SELLER
    assert final["outcome"]["seller_paid"] == SELLER
    assert final["outcome"]["next_day_inflow"] == 0.0
    assert final["outcome"]["loan_repaid"] == 0.0
    assert final["outcome"]["repayment_contract_status"] == "ACTIVE"
    # The pre-created inflow contract stays DRAFT: never signed, never run,
    # never DEFAULTED, no ledger entries.
    assert _contract(env, room, inflow_id)["status"] == "DRAFT"
    assert _contract(env, room, inflow_id)["rule_state"] == {}
    assert _rule_payloads(env, room, inflow_id, "r_inflow") == []
    assert _contract(env, room, repay_id)["status"] == "ACTIVE"
    assert _contract(env, room, repay_id)["rule_state"] == {}
    assert _rule_payloads(env, room, repay_id, "r_repay") == []
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bluegold"]) == INFLOW
    assert _cash_at(env, room, REPAYMENT_ACCOUNT) == 0.0
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bank"]) == credits(1)
    assert _status_at(env, room, REPAYMENT_ACCOUNT) == "BANKRUPT"
    _assert_balances(
        env,
        room,
        {
            "project:bluegold": credits(88),
            "project:bank": credits(1),
            "project:logistics": credits(2),
            "project:broker": credits(11),
            "external:seller": credits(80),
            "external:repayment": 0.0,
            "external:old_project": 0.0,
            "external:customer": credits(10),
        },
        "fully drained external payer",
    )
    # info 2 + loan 2 + closing 6 + unrelated 88 transfer 2; no inflow/repay rows.
    assert len(_all_ledger(env, room)) == 12

    # Public and private texts agree with the actual 0 receipt / 0 repayment and
    # never claim arrival or full repayment.
    history = final["personal_history"]
    public_blob = _public_text(env, room) + "\n" + _chronicle_text(env, room)
    assert PUBLIC_RESULT_SUCCESS in public_blob
    assert "指定经营回款尚未到账" in public_blob
    assert PUBLIC_NEXT_DAY_SUCCESS not in public_blob
    _assert_absent(public_blob, ("已按约清偿", "已清偿", "经营回款到账"), "full drain public")
    assert "次日经营回款 0 万，实际偿还银行 0 万" in history["bluegold"]["review_text"]
    assert "项目账户最终 88 万（较开局 26 万）" in history["bluegold"]["review_text"]
    assert "实际收回 0 万" in history["bank"]["review_text"]
    assert "交割完成" in history["bank"]["review_text"]
    assert "已按约清偿" not in json.dumps(history, ensure_ascii=False)

    # Retry is idempotent: no new ledger/events/messages and no state change;
    # the inflow stays DRAFT and the repayment obligation stays ACTIVE.
    before = (
        _ledger_count(env, room),
        _event_count(env, room),
        _public_text(env, room),
        _inbox_text(env, "user:bluegold", room),
        _inbox_text(env, "user:bank", room),
    )
    again = env.next_day(room)
    assert again["phase"] == "finalized"
    assert again["outcome"] == final["outcome"]
    assert (
        _ledger_count(env, room),
        _event_count(env, room),
        _public_text(env, room),
        _inbox_text(env, "user:bluegold", room),
        _inbox_text(env, "user:bank", room),
    ) == before
    assert _contract(env, room, inflow_id)["status"] == "DRAFT"
    assert _contract(env, room, repay_id)["status"] == "ACTIVE"


def test_inflow_arrived_but_cash_spent_before_repayment_does_not_pay(env):
    room = env.room
    contracts = _independent_closing(env, room)
    loan_id = contracts["loan"]["contract_id"]
    repay_id = contracts["repayment"]["contract_id"]
    env.set_time(D3_12)
    state = _crash_next_day(env, room, fail_call=2)  # inflow paid; repayment not run yet
    inflow_id = state["contracts"].get("next_day_inflow") or state["steps"]["next_day_inflow"]
    assert _contract(env, room, inflow_id)["status"] == "SETTLED"
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bluegold"]) == INFLOW
    assert _contract(env, room, repay_id)["status"] == "ACTIVE"

    # Lawfully transfer the arrived cash out before repayment runs.
    _legal_transfer(
        env,
        room,
        from_account=PROJECT_ACCOUNTS["bluegold"],
        to_account=OLD_PROJECT_ACCOUNT,
        amount=INFLOW,
        actor="user:bluegold",
        title="spending the arrived operating receipt",
    )
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bluegold"]) == 0.0
    final = env.next_day(room)

    inflow_payload = _one_rule_payload(env, room, inflow_id, "r_inflow")
    repay_payload = _one_rule_payload(env, room, repay_id, "r_repay")
    # The inflow really arrived (88 万 credited once), but current cash is 0,
    # so repayment's cash condition is false and nothing is paid.
    assert inflow_payload["executed"] is True
    assert ("project:bluegold", "CASH", "CASH", INFLOW) in _ledger_for(
        env, room, inflow_payload["settlement_event_id"]
    )
    assert repay_payload["executed"] is False and repay_payload["reason"] == "condition false"
    assert _read_for(repay_payload, f"contract.status:{loan_id}")["value"] == "SETTLED"
    assert _read_for(repay_payload, f"contract.status:{inflow_id}")["value"] == "SETTLED"
    assert _read_for(repay_payload, "cash:project:bluegold")["value"] == 0.0
    assert _comparison_for(repay_payload, "cash:project:bluegold")["result"] is False

    assert final["outcome"]["project_succeeded"] is True
    assert final["outcome"]["next_day_inflow"] == INFLOW
    assert final["outcome"]["loan_repaid"] == 0.0
    assert final["outcome"]["repayment_contract_status"] == "ACTIVE"
    assert _contract(env, room, inflow_id)["status"] == "SETTLED"
    assert _contract(env, room, repay_id)["status"] == "ACTIVE"
    assert _contract(env, room, repay_id)["rule_state"] == {}
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bluegold"]) == 0.0
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bank"]) == credits(1)
    assert _cash_at(env, room, OLD_PROJECT_ACCOUNT) == INFLOW

    # Public/private text reports arrival (88) and zero repayment, not "settled".
    history = final["personal_history"]
    public_blob = _public_text(env, room) + "\n" + _chronicle_text(env, room)
    assert PUBLIC_RESULT_SUCCESS in public_blob
    assert "次日，蓝金收到经营回款，尚未确认全部清偿" in public_blob
    assert PUBLIC_NEXT_DAY_SUCCESS not in public_blob
    assert "次日经营回款 88 万，实际偿还银行 0 万" in history["bluegold"]["review_text"]
    assert "实际收回 0 万" in history["bank"]["review_text"]
    assert "已按约清偿" not in json.dumps(history, ensure_ascii=False)

    # Redaction: bluegold can see its own cash=0 and identify the failing cash
    # condition; bank cannot see cash/inflow and only sees the loan is SETTLED.
    bg = _http_payload(env, room, repay_id, "user:bluegold")
    bank = _http_payload(env, room, repay_id, "user:bank")
    assert _read_for(bg, "cash:project:bluegold")["value"] == 0.0
    assert _read_for(bg, f"contract.status:{inflow_id}")["value"] is None
    assert _comparison_for(bg, "cash:project:bluegold")["result"] is False
    assert _comparison_for(bg, f"contract.status:{inflow_id}")["result"] is None
    assert _read_for(bank, "cash:project:bluegold")["value"] is None
    assert _read_for(bank, f"contract.status:{inflow_id}")["value"] is None
    assert _read_for(bank, f"contract.status:{loan_id}")["value"] == "SETTLED"
    assert _comparison_for(bank, "cash:project:bluegold")["result"] is None
    assert _comparison_for(bank, f"contract.status:{inflow_id}")["result"] is None
    ex_bg = explain_contract_execution(repay_id, observer="user:bluegold")
    ex_bank = explain_contract_execution(repay_id, observer="user:bank")
    assert ex_bg["condition"]["result"] is False
    assert ex_bg["condition"]["redacted"] is True
    cash_cmp = _comparison_in(ex_bg["condition"]["recorded_comparisons"], "cash:project:bluegold")
    assert cash_cmp["result"] is False and cash_cmp["left_value"] == 0.0
    assert _comparison_in(ex_bank["condition"]["recorded_comparisons"], "cash:project:bluegold")["result"] is None
    assert ex_bank["actual"]["cash_total"] == 0
    assert ex_bank["claims"]["can_claim_money_arrived"] is False


# ---------------------------------------------------------------------------
# Path 7: borrower / bank bankruptcy or restriction
# ---------------------------------------------------------------------------


def test_borrower_project_bankrupt_after_closing_revives_for_inflow_and_repayment(env):
    room = env.room
    _independent_closing(env, room)
    # After the purchase the project account is empty and the system's own
    # settlement refresh marks it BANKRUPT; the personal account stays ACTIVE.
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bluegold"]) == 0.0
    assert _status_at(env, room, PROJECT_ACCOUNTS["bluegold"]) == "BANKRUPT"
    assert _status_at(env, room, "user:bluegold") == "ACTIVE"
    assert _cash_at(env, room, "user:bluegold") == credits(1)

    env.set_time(D3_12)
    final = env.next_day(room)
    assert final["outcome"]["next_day_inflow"] == INFLOW
    assert final["outcome"]["loan_repaid"] == REPAY
    assert final["outcome"]["repayment_contract_status"] == "SETTLED"
    _assert_balances(env, room, _b1_expected_final(), "borrower project revived")
    assert _status_at(env, room, PROJECT_ACCOUNTS["bluegold"]) == "ACTIVE"
    assert _status_at(env, room, "user:bluegold") == "ACTIVE"


def test_borrower_project_bankrupt_after_failed_purchase_keeps_debt_active(env):
    room = env.room
    contracts = _independent_contracts(env, room, pay_info=True)
    loan_id = contracts["loan"]["contract_id"]
    repay_id = contracts["repayment"]["contract_id"]
    close_id = contracts["closing"]["contract_id"]
    _disburse_loan(env, room, contracts)
    _sign_activate_repayment(env, room, contracts)
    _sign_activate(env, room, close_id)
    # Legitimately move the 80 万 loan proceeds out; the purchase attempt then
    # finds no cash and the project account is BANKRUPT (personal stays ACTIVE).
    _legal_transfer(
        env,
        room,
        from_account=PROJECT_ACCOUNTS["bluegold"],
        to_account="external:customer",
        amount=SELLER,
        actor="user:bluegold",
        title="borrower transfers loan proceeds away",
    )
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bluegold"]) == 0.0
    assert _status_at(env, room, PROJECT_ACCOUNTS["bluegold"]) == "BANKRUPT"
    assert _status_at(env, room, "user:bluegold") == "ACTIVE"

    env.set_time(DEADLINE)
    _run(env, room, close_id)
    assert _contract(env, room, close_id)["status"] == "DEFAULTED"
    env.set_time(D3_12)
    final = env.next_day(room)
    assert final["outcome"]["project_succeeded"] is False
    assert final["outcome"]["independent_loan_received"] == LOAN
    assert final["outcome"]["old_project_loss_paid"] is False
    assert final["outcome"]["repayment_contract_status"] == "ACTIVE"
    assert _contract(env, room, loan_id)["status"] == "SETTLED"
    assert _contract(env, room, repay_id)["status"] == "ACTIVE"
    assert _contract(env, room, final["contracts"]["old_project_loss"])["status"] == "DEFAULTED"
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bluegold"]) == 0.0
    assert _cash_at(env, room, "external:customer") == credits(90)
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bank"]) == credits(3)
    assert _status_at(env, room, PROJECT_ACCOUNTS["bluegold"]) == "BANKRUPT"
    assert _status_at(env, room, "user:bluegold") == "ACTIVE"

    history = final["personal_history"]
    _assert_failure_history(history)
    assert "项目账户最终 0 万" in history["bluegold"]["review_text"]
    assert "旧项目外部损失未从项目账户支付" in history["bank"]["review_text"]
    assert "已按约清偿" not in json.dumps(history, ensure_ascii=False)

    # Paying 88 万 into the project later revives the account but still cannot
    # trigger repayment: the purchase failed and the designated inflow never
    # settled.  The debt is neither paid nor silently forgiven.
    _legal_transfer(
        env,
        room,
        from_account=REPAYMENT_ACCOUNT,
        to_account=PROJECT_ACCOUNTS["bluegold"],
        amount=INFLOW,
        actor="user:bank",
        title="third-party cash after failed purchase",
    )
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bluegold"]) == INFLOW
    assert _status_at(env, room, PROJECT_ACCOUNTS["bluegold"]) == "ACTIVE"
    _run(env, room, repay_id)
    assert _contract(env, room, repay_id)["status"] == "ACTIVE"
    assert _contract(env, room, repay_id)["rule_state"] == {}
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bank"]) == credits(3)
    payload = _one_rule_payload(env, room, repay_id, "r_repay")
    assert payload["executed"] is False
    assert _read_for(payload, f"contract.status:{_inflow_id()}")["value"] == "DRAFT"
    assert _read_for(payload, "cash:project:bluegold")["value"] == INFLOW


def test_bankrupt_bank_project_account_can_still_receive_repayment(env):
    room = env.room
    contracts = _independent_closing(env, room)
    repay_id = contracts["repayment"]["contract_id"]
    # After closing the bank project account holds 1 万; move 0.8 万 out so it
    # is below the 2720 threshold.  user:bank stays ACTIVE (personal account).
    _legal_transfer(
        env,
        room,
        from_account=PROJECT_ACCOUNTS["bank"],
        to_account=OLD_PROJECT_ACCOUNT,
        amount=credits(0.8),
        actor="user:bank",
        title="bank project account below survival line",
    )
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bank"]) == credits(0.2)
    assert _status_at(env, room, PROJECT_ACCOUNTS["bank"]) == "BANKRUPT"
    assert _status_at(env, room, "user:bank") == "ACTIVE"

    env.set_time(D3_12)
    final = env.next_day(room)
    assert final["outcome"]["loan_repaid"] == REPAY
    assert final["outcome"]["repayment_contract_status"] == "SETTLED"
    assert _contract(env, room, repay_id)["status"] == "SETTLED"
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bank"]) == credits(20.2)
    assert _status_at(env, room, PROJECT_ACCOUNTS["bank"]) == "ACTIVE"
    assert _status_at(env, room, "user:bank") == "ACTIVE"
    _assert_balances(
        env,
        room,
        {
            "project:bluegold": credits(68),
            "project:bank": credits(20.2),
            "project:logistics": credits(2),
            "project:broker": credits(11),
            "external:seller": credits(80),
            "external:repayment": 0.0,
            "external:old_project": credits(0.8),
            "external:customer": credits(10),
        },
        "bankrupt bank project received repayment",
    )


def test_bankrupt_bank_personal_account_scenario_repayment_still_pays(env):
    room = env.room
    contracts = _independent_closing(env, room)
    repay_id = contracts["repayment"]["contract_id"]
    # Make the bank's *personal* account BANKRUPT (project:bank stays ACTIVE).
    _legal_transfer(
        env,
        room,
        from_account="user:bank",
        to_account=OLD_PROJECT_ACCOUNT,
        amount=credits(0.8),
        actor="user:bank",
        title="bank personal account below survival line",
    )
    assert _cash_at(env, room, "user:bank") == credits(0.2)
    assert _status_at(env, room, "user:bank") == "BANKRUPT"
    assert _status_at(env, room, PROJECT_ACCOUNTS["bank"]) == "ACTIVE"

    env.set_time(D3_12)
    final = env.next_day(room)
    # The scenario's next-day settlement triggers the existing repayment
    # obligation internally; restricted status does not block old obligations
    # and does not forgive the debt.
    assert final["outcome"]["loan_repaid"] == REPAY
    assert final["outcome"]["repayment_contract_status"] == "SETTLED"
    assert _contract(env, room, repay_id)["status"] == "SETTLED"
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bank"]) == credits(21.0)
    assert _cash_at(env, room, "user:bank") == credits(0.2)
    assert _status_at(env, room, "user:bank") == "BANKRUPT"
    assert _status_at(env, room, PROJECT_ACCOUNTS["bank"]) == "ACTIVE"


@pytest.mark.xfail(
    strict=False,
    reason=(
        "authorization boundary (api.py/contracts.py out of P2 write scope): "
        "POST /contracts/{id}/run_rules does not call assert_player_can_act; a "
        "BANKRUPT party can trigger an existing ACTIVE manual rule and move "
        "20 万. Policy decision pending (old obligations still settle)."
    ),
)
def test_bankrupt_party_cannot_trigger_manual_run_rules_over_http(env):
    room = env.room
    contracts = _independent_closing(env, room)
    repay_id = contracts["repayment"]["contract_id"]
    _legal_transfer(
        env,
        room,
        from_account="user:bank",
        to_account=OLD_PROJECT_ACCOUNT,
        amount=credits(0.8),
        actor="user:bank",
        title="bank personal account below survival line",
    )
    assert _status_at(env, room, "user:bank") == "BANKRUPT"
    env.set_time(D3_12)
    _crash_next_day(env, room, fail_call=2)  # inflow SETTLED, repayment not yet run
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bluegold"]) == INFLOW
    resp = env.client.post(
        f"/contracts/{repay_id}/run_rules",
        headers=env.player_headers("user:bank", room),
        json={"actor_id": "user:bank"},
    )
    # Desired: restricted read-only account cannot trigger; observed: 200 and
    # the 20 万 repayment executes (bluegold -> 68 万, bank project -> 21 万).
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bluegold"]) == INFLOW
    assert resp.status_code == 403, resp.text


# ---------------------------------------------------------------------------
# Path 8: loan contract and repayment condition disagree
# ---------------------------------------------------------------------------


def test_inflow_settled_without_loan_does_not_create_or_forgive_debt(env):
    room = env.room
    contracts = _independent_contracts(env, room, pay_info=True)
    loan_id = contracts["loan"]["contract_id"]
    repay_id = contracts["repayment"]["contract_id"]
    close_id = contracts["closing"]["contract_id"]

    # The purchase is funded by a lawful 18 万 transfer from project:bank, not
    # by the loan contract.  The borrower signs repayment/closing but never
    # draws the loan, so the closing (which only needs repayment ACTIVE) can
    # still settle.
    _legal_transfer(
        env,
        room,
        from_account=PROJECT_ACCOUNTS["bank"],
        to_account=PROJECT_ACCOUNTS["bluegold"],
        amount=LOAN,
        actor="user:bank",
        title="purchase funding outside the loan contract",
    )
    _sign_activate_repayment(env, room, contracts)
    _sign_activate(env, room, close_id)
    _run(env, room, close_id)
    assert _contract(env, room, loan_id)["status"] == "DRAFT"
    assert _contract(env, room, close_id)["status"] == "SETTLED"
    assert _cash_at(env, room, SELLER_ACCOUNT) == SELLER
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bluegold"]) == 0.0
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bank"]) == credits(1)

    env.set_time(D3_12)
    final = env.next_day(room)
    assert final["outcome"]["project_succeeded"] is True
    assert final["outcome"]["independent_loan_received"] == 0.0
    assert final["outcome"]["next_day_inflow"] == INFLOW
    assert final["outcome"]["loan_repaid"] == 0.0
    assert final["outcome"]["repayment_contract_status"] == "ACTIVE"
    assert _contract(env, room, loan_id)["status"] == "DRAFT"
    assert _contract(env, room, final["contracts"]["next_day_inflow"])["status"] == "SETTLED"
    assert _contract(env, room, repay_id)["status"] == "ACTIVE"
    assert _contract(env, room, repay_id)["rule_state"] == {}
    # The 88 万 operating inflow really arrived and stays with the project
    # account; no debt was invented, no repayment was taken, none was forgiven.
    _assert_balances(
        env,
        room,
        {
            "project:bluegold": credits(88),
            "project:bank": credits(1),
            "project:logistics": credits(2),
            "project:broker": credits(11),
            "external:seller": credits(80),
            "external:repayment": 0.0,
            "external:old_project": 0.0,
            "external:customer": credits(10),
        },
        "inflow without loan",
    )

    payload = _one_rule_payload(env, room, repay_id, "r_repay")
    assert payload["executed"] is False and payload["reason"] == "condition false"
    assert _read_for(payload, f"contract.status:{loan_id}")["value"] == "DRAFT"
    assert _read_for(payload, f"contract.status:{_inflow_id()}")["value"] == "SETTLED"
    assert _read_for(payload, "cash:project:bluegold")["value"] == INFLOW
    assert _comparison_for(payload, f"contract.status:{loan_id}")["result"] is False
    assert _comparison_for(payload, f"contract.status:{_inflow_id()}")["result"] is True
    assert _comparison_for(payload, "cash:project:bluegold")["result"] is True

    history = final["personal_history"]
    public_blob = _public_text(env, room) + "\n" + _chronicle_text(env, room)
    assert PUBLIC_RESULT_SUCCESS in public_blob
    assert "次日，蓝金收到经营回款，尚未确认全部清偿" in public_blob
    assert PUBLIC_NEXT_DAY_SUCCESS not in public_blob
    assert "次日经营回款 88 万，实际偿还银行 0 万" in history["bluegold"]["review_text"]
    assert "实际收回 0 万" in history["bank"]["review_text"]
    assert "独立放款" not in history["bluegold"]["review_text"]
    assert "独立放款" not in history["bank"]["review_text"]
    assert "已按约清偿" not in json.dumps(history, ensure_ascii=False)

    # Both parties can identify the failing condition (loan is DRAFT) without
    # seeing the other contract's raw status or cash the observer cannot read.
    bg = _http_payload(env, room, repay_id, "user:bluegold")
    bank = _http_payload(env, room, repay_id, "user:bank")
    assert _read_for(bg, f"contract.status:{loan_id}")["value"] == "DRAFT"
    assert _read_for(bg, f"contract.status:{_inflow_id()}")["value"] is None
    assert _read_for(bg, "cash:project:bluegold")["value"] == INFLOW
    assert _comparison_for(bg, f"contract.status:{loan_id}")["result"] is False
    assert _comparison_for(bg, f"contract.status:{_inflow_id()}")["result"] is None
    assert _read_for(bank, f"contract.status:{loan_id}")["value"] == "DRAFT"
    assert _read_for(bank, f"contract.status:{_inflow_id()}")["value"] is None
    assert _read_for(bank, "cash:project:bluegold")["value"] is None
    assert _comparison_for(bank, f"contract.status:{loan_id}")["result"] is False
    assert _comparison_for(bank, "cash:project:bluegold")["result"] is None
    for actor in ("user:logistics", "user:observer"):
        assert _http_rule_event(env, room, repay_id, actor).status_code == 403

    ex_bg = explain_contract_execution(repay_id, observer="user:bluegold")
    ex_bank = explain_contract_execution(repay_id, observer="user:bank")
    ex_log = explain_contract_execution(repay_id, observer="user:logistics")
    assert ex_bg["status"] == "ok" and ex_bg["condition"]["result"] is False
    assert ex_bg["condition"]["redacted"] is True
    assert _read_value(ex_bg["condition"]["recorded_reads"], f"contract.status:{loan_id}")["value"] == "DRAFT"
    assert _read_value(ex_bg["condition"]["recorded_reads"], f"contract.status:{_inflow_id()}")["value"] is None
    assert _read_value(ex_bg["condition"]["recorded_reads"], "cash:project:bluegold")["value"] == INFLOW
    loan_cmp_bg = _comparison_in(ex_bg["condition"]["recorded_comparisons"], f"contract.status:{loan_id}")
    assert loan_cmp_bg["result"] is False and loan_cmp_bg["left_value"] == "DRAFT"
    assert _comparison_in(ex_bg["condition"]["recorded_comparisons"], "cash:project:bluegold")["result"] is True
    assert _comparison_in(ex_bg["condition"]["recorded_comparisons"], f"contract.status:{_inflow_id()}")["result"] is None
    assert ex_bank["status"] == "ok" and ex_bank["condition"]["redacted"] is True
    assert _read_value(ex_bank["condition"]["recorded_reads"], f"contract.status:{loan_id}")["value"] == "DRAFT"
    assert _read_value(ex_bank["condition"]["recorded_reads"], "cash:project:bluegold")["value"] is None
    assert _comparison_in(ex_bank["condition"]["recorded_comparisons"], f"contract.status:{loan_id}")["result"] is False
    assert ex_bank["actual"]["cash_total"] == 0
    assert ex_bank["claims"]["can_claim_money_arrived"] is False
    assert ex_log["status"] == "denied"
    assert "DRAFT" not in json.dumps(ex_log, ensure_ascii=False)


def test_loan_inflow_mismatch_worlds_have_empty_repayment_ledger_and_same_bank_view(env):
    # World X: loan SETTLED, designated inflow still DRAFT, 88 万 cash arrives
    # from an unrelated transfer.
    room_x = env.new_room()
    cx = _independent_closing(env, room_x)
    repay_x = cx["repayment"]["contract_id"]
    loan_x = cx["loan"]["contract_id"]
    inflow_id = _inflow_id()
    _legal_transfer(
        env,
        room_x,
        from_account=REPAYMENT_ACCOUNT,
        to_account=PROJECT_ACCOUNTS["bluegold"],
        amount=INFLOW,
        actor="user:bank",
        title="world X unrelated cash",
    )
    ledger_x_before = _ledger_count(env, room_x)
    _run(env, room_x, repay_x)

    # World Y: loan SETTLED, designated inflow SETTLED early, the 88 万 is then
    # spent, so current cash is 0.
    room_y = env.new_room()
    cy = _independent_closing(env, room_y)
    repay_y = cy["repayment"]["contract_id"]
    loan_y = cy["loan"]["contract_id"]
    with env.use_room(room_y):
        inflow_service = ContractService(SqliteEventStore())
        inflow_service.sign_contract(contract_id=inflow_id, signer=REPAYMENT_ACCOUNT)
        inflow_service.activate_contract(contract_id=inflow_id, actor_id=REPAYMENT_ACCOUNT)
        inflow_service.run_rules(contract_id=inflow_id, actor_id=REPAYMENT_ACCOUNT)
    _legal_transfer(
        env,
        room_y,
        from_account=PROJECT_ACCOUNTS["bluegold"],
        to_account=OLD_PROJECT_ACCOUNT,
        amount=INFLOW,
        actor="user:bluegold",
        title="world Y spends the inflow",
    )
    ledger_y_before = _ledger_count(env, room_y)
    _run(env, room_y, repay_y)

    # Both worlds: repayment did not pay and did not change any ledger row.
    for room, repay in ((room_x, repay_x), (room_y, repay_y)):
        assert _contract(env, room, repay)["status"] == "ACTIVE"
        assert _contract(env, room, repay)["rule_state"] == {}
        payload = _one_rule_payload(env, room, repay, "r_repay")
        assert payload["executed"] is False and payload["reason"] == "condition false"
        assert payload["settlement_event_id"] is None
    assert _ledger_count(env, room_x) == ledger_x_before
    assert _ledger_count(env, room_y) == ledger_y_before
    assert _cash_at(env, room_x, PROJECT_ACCOUNTS["bluegold"]) == INFLOW
    assert _cash_at(env, room_y, PROJECT_ACCOUNTS["bluegold"]) == 0.0
    assert _cash_at(env, room_x, PROJECT_ACCOUNTS["bank"]) == credits(1)
    assert _cash_at(env, room_y, PROJECT_ACCOUNTS["bank"]) == credits(1)
    assert _contract(env, room_x, loan_x)["status"] == "SETTLED"
    assert _contract(env, room_y, loan_y)["status"] == "SETTLED"
    assert _contract(env, room_x, inflow_id)["status"] == "DRAFT"
    assert _contract(env, room_y, inflow_id)["status"] == "SETTLED"

    # Raw audit views differ (as they should); bank's redacted output is identical.
    raw_x = _one_rule_payload(env, room_x, repay_x, "r_repay")
    raw_y = _one_rule_payload(env, room_y, repay_y, "r_repay")
    assert _read_for(raw_x, f"contract.status:{inflow_id}")["value"] == "DRAFT"
    assert _read_for(raw_y, f"contract.status:{inflow_id}")["value"] == "SETTLED"
    assert _read_for(raw_x, "cash:project:bluegold")["value"] == INFLOW
    assert _read_for(raw_y, "cash:project:bluegold")["value"] == 0.0

    bank_x = _http_payload(env, room_x, repay_x, "user:bank")
    bank_y = _http_payload(env, room_y, repay_y, "user:bank")
    assert bank_x == bank_y
    assert _read_for(bank_x, f"contract.status:{loan_x}")["value"] == "SETTLED"
    assert _read_for(bank_x, f"contract.status:{inflow_id}")["value"] is None
    assert _read_for(bank_x, "cash:project:bluegold")["value"] is None
    assert _comparison_for(bank_x, "cash:project:bluegold")["result"] is None
    assert _comparison_for(bank_x, f"contract.status:{inflow_id}")["result"] is None
    assert _comparison_for(bank_x, f"contract.status:{loan_x}")["result"] is True

    # Bluegold sees its own cash: X shows all visible subconditions true while
    # the overall result is false (so the withheld inflow status is the failing
    # one); Y directly shows the failing cash condition (0 < 88 万).  Neither
    # output discloses the inflow's raw status value.
    bg_x = _http_payload(env, room_x, repay_x, "user:bluegold")
    bg_y = _http_payload(env, room_y, repay_y, "user:bluegold")
    assert "DRAFT" not in json.dumps(bg_x, ensure_ascii=False)
    assert _read_for(bg_x, "cash:project:bluegold")["value"] == INFLOW
    assert _read_for(bg_x, f"contract.status:{inflow_id}")["value"] is None
    assert _comparison_for(bg_x, "cash:project:bluegold")["result"] is True
    assert _comparison_for(bg_x, f"contract.status:{inflow_id}")["result"] is None
    assert bg_x["condition_evidence"]["result"] is False
    assert _read_for(bg_y, "cash:project:bluegold")["value"] == 0.0
    assert _read_for(bg_y, f"contract.status:{inflow_id}")["value"] is None
    cash_cmp_y = _comparison_for(bg_y, "cash:project:bluegold")
    assert cash_cmp_y["result"] is False and cash_cmp_y["left_value"] == 0.0
    assert _comparison_for(bg_y, f"contract.status:{inflow_id}")["result"] is None

    for room, repay in ((room_x, repay_x), (room_y, repay_y)):
        for actor in ("user:logistics", "user:observer"):
            assert _http_rule_event(env, room, repay, actor).status_code == 403

    # Explanations follow the same boundary: bank's recorded condition is
    # identical across the two hidden worlds; bluegold's differs only in its
    # own cash reading and can point to the failing cash condition in Y.
    with env.use_room(room_x):
        ex_x_bank = explain_contract_execution(repay_x, observer="user:bank")
        ex_x_bg = explain_contract_execution(repay_x, observer="user:bluegold")
    with env.use_room(room_y):
        ex_y_bank = explain_contract_execution(repay_y, observer="user:bank")
        ex_y_bg = explain_contract_execution(repay_y, observer="user:bluegold")
    assert ex_x_bank["status"] == "ok" and ex_y_bank["status"] == "ok"
    assert ex_x_bank["condition"]["result"] is False
    assert ex_y_bank["condition"]["result"] is False
    assert (
        ex_x_bank["condition"]["recorded_reads"]
        == ex_y_bank["condition"]["recorded_reads"]
    )
    assert (
        ex_x_bank["condition"]["recorded_comparisons"]
        == ex_y_bank["condition"]["recorded_comparisons"]
    )
    assert ex_x_bank["condition"]["redacted"] is True
    assert ex_y_bank["condition"]["redacted"] is True
    assert "880000" not in json.dumps(ex_y_bank["condition"]["recorded_reads"], ensure_ascii=False)

    assert ex_x_bg["status"] == "ok" and ex_y_bg["status"] == "ok"
    assert _read_value(ex_x_bg["condition"]["recorded_reads"], "cash:project:bluegold")["value"] == INFLOW
    assert _read_value(ex_y_bg["condition"]["recorded_reads"], "cash:project:bluegold")["value"] == 0.0
    assert _comparison_in(ex_y_bg["condition"]["recorded_comparisons"], "cash:project:bluegold")["result"] is False
    assert _comparison_in(ex_x_bg["condition"]["recorded_comparisons"], f"contract.status:{inflow_id}")["result"] is None
    assert _comparison_in(ex_y_bg["condition"]["recorded_comparisons"], f"contract.status:{inflow_id}")["result"] is None
    assert ex_x_bg["condition"]["result"] is False and ex_y_bg["condition"]["result"] is False
    assert ex_x_bg["actual"]["cash_total"] == 0 and ex_y_bg["actual"]["cash_total"] == 0
    assert ex_x_bg["claims"]["can_claim_money_arrived"] is False
    assert ex_y_bg["claims"]["can_claim_money_arrived"] is False
