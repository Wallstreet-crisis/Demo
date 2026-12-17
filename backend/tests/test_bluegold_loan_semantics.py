"""Bluegold independent-loan semantics, paths 1-5 (设计13 §3/§5, 设计15 §二.A-C).

Independent financing (``financing_mode="independent"``) disburses a separate
loan contract before/independently of the purchase.  The purchase closing needs
the repayment contract to be ACTIVE, but it does not require the loan to be
settled; the next-day inflow is a separate external contract and repayment is
gated on all three: loan SETTLED, designated inflow SETTLED, cash >= 88 万.

This file records the *current* semantics of paths 1-5 requested in the P2
brief (paths 6-8 live in ``test_bluegold_loan_semantics_settlement.py``), using
real SQLite rooms, real services and lawful contract/ledger transfers only.  It
never edits accounts, contracts or ledger rows directly, and every outgoing leg
is signed by the account controller (auth-debit).

Explicitly pending economic decisions (NOT decided here and NOT added as new
rules): unconditional recourse, due date, penalty interest, forced disposal or
auction, debt forgiveness, principal-vs-agreed-amount priority, whether a
failed designated inflow may be cured, and whether an already-disbursed loan
without a signed repayment contract creates an enforceable debt.  Tests assert
only the written terms and what actually happened.

Known boundary (reported, not fixed here because ``api.py`` / ``contracts.py``
are outside the P2 write scope): the xfail case in the companion file covers a
BANKRUPT party triggering an existing manual rule over HTTP.  A fully drained
external inflow payer is handled in ``next_day`` as "designated inflow did not
happen" and is covered by a passing test there.
"""

from __future__ import annotations

import json

import pytest

from ifrontier.infra.sqlite.contracts import get_contract as get_contract_record
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import get_snapshot
from ifrontier.services.bluegold import (
    OLD_PROJECT_ACCOUNT,
    OLD_PROJECT_LOSS,
    PROJECT_ACCOUNTS,
    PROJECT_INITIAL,
    PUBLIC_NEXT_DAY_FAILURE,
    PUBLIC_NEXT_DAY_SUCCESS,
    PUBLIC_RESULT_FAILURE_B,
    PUBLIC_RESULT_SUCCESS,
    REPAYMENT_ACCOUNT,
    SCENARIO_SEED,
    SELLER_ACCOUNT,
    SELLER_PRICE,
    SHIPPING_FEE,
    SLOT_HOLDER,
    BlueGoldScenarioService,
    credits,
    scenario_contract_id,
)
from ifrontier.services.contracts import ContractService
from ifrontier.services.economic_explain import explain_contract_execution
from test_bluegold_playthrough import (
    D1,
    D2_12,
    D2_15,
    D3_12,
    DEADLINE,
    MARKERS,
    SLOT_ID,
    _assert_absent,
    _assert_balances,
    _b1_expected_final,
    _business_signature,
    _cash,
    _cash_ledger_rows,
    _chronicle_text,
    _claim_all,
    _contract,
    _event_count,
    _inbox_text,
    _ledger_count,
    _legal_transfer,
    _prepare_resolved,
    _public_text,
    _right,
    _run,
    _sign_activate,
    _sign_activate_run,
    env,
)

LOAN = credits(18)
REPAY = credits(20)
INFLOW = credits(88)
SELLER = credits(80)
FEE = credits(2)


# ---------------------------------------------------------------------------
# Real-room helpers (all reads use env.use_room; no direct DB mutations)
# ---------------------------------------------------------------------------


def _cash_at(env, room, account_id):
    with env.use_room(room):
        return _cash(account_id)


def _status_at(env, room, account_id):
    with env.use_room(room):
        return get_snapshot(account_id).status


def _independent_contracts(env, room, *, pay_info=True):
    return _prepare_resolved(env, room, pay_info=pay_info, financing_mode="independent")


def _disburse_loan(env, room, contracts):
    _sign_activate_run(env, room, contracts["loan"]["contract_id"])


def _sign_activate_repayment(env, room, contracts):
    _sign_activate(env, room, contracts["repayment"]["contract_id"])


def _independent_closing(env, room, *, pay_info=True):
    contracts = _independent_contracts(env, room, pay_info=pay_info)
    _disburse_loan(env, room, contracts)
    _sign_activate_repayment(env, room, contracts)
    _sign_activate(env, room, contracts["closing"]["contract_id"])
    _run(env, room, contracts["closing"]["contract_id"])
    return contracts


def _play_independent_b1(env, room):
    contracts = _independent_closing(env, room)
    env.set_time(D3_12)
    return {"contracts": contracts, "final": env.next_day(room)}


def _rule_executions(env, room, contract_id):
    with env.use_room(room):
        rows = get_connection().execute(
            "SELECT event_id, occurred_at, actor_user_id, payload_json FROM events "
            "WHERE contract_id = ? AND lower(event_type) LIKE '%rule_executed%' "
            "ORDER BY rowid",
            (str(contract_id),),
        ).fetchall()
    return [
        {
            "event_id": str(row["event_id"]),
            "occurred_at": str(row["occurred_at"]),
            "actor_user_id": row["actor_user_id"],
            "payload": json.loads(row["payload_json"] or "{}"),
        }
        for row in rows
    ]


def _rule_payloads(env, room, contract_id, rule_id):
    return [
        item["payload"]
        for item in _rule_executions(env, room, contract_id)
        if item["payload"].get("rule_id") == rule_id
    ]


def _one_rule_payload(env, room, contract_id, rule_id):
    payloads = _rule_payloads(env, room, contract_id, rule_id)
    assert len(payloads) == 1, (rule_id, payloads)
    return payloads[0]


def _all_ledger(env, room):
    with env.use_room(room):
        rows = get_connection().execute(
            "SELECT event_id, account_id, asset_type, symbol, delta "
            "FROM ledger_entries ORDER BY rowid"
        ).fetchall()
    return [
        (
            str(row["event_id"]),
            str(row["account_id"]),
            str(row["asset_type"]),
            str(row["symbol"]),
            round(float(row["delta"]), 2),
        )
        for row in rows
    ]


def _ledger_for(env, room, settlement_event_id):
    with env.use_room(room):
        rows = get_connection().execute(
            "SELECT account_id, asset_type, symbol, delta FROM ledger_entries "
            "WHERE event_id = ? ORDER BY rowid",
            (str(settlement_event_id),),
        ).fetchall()
    return [
        (
            str(row["account_id"]),
            str(row["asset_type"]),
            str(row["symbol"]),
            round(float(row["delta"]), 2),
        )
        for row in rows
    ]


def _read_value(entries, prefix):
    entries = entries or []
    matches = [item for item in entries if str(item.get("ref", "")).startswith(prefix)]
    assert len(matches) == 1, (prefix, entries)
    return matches[0]


def _read_for(payload, prefix):
    return _read_value((payload.get("condition_evidence") or {}).get("reads"), prefix)


def _comparison_in(entries, prefix):
    entries = entries or []
    matches = [
        item
        for item in entries
        if str((item.get("left") or {}).get("var", "")).startswith(prefix)
    ]
    assert len(matches) == 1, (prefix, entries)
    return matches[0]


def _comparison_for(payload, prefix):
    return _comparison_in((payload.get("condition_evidence") or {}).get("comparisons"), prefix)


def _http_rule_event(env, room, contract_id, actor):
    return env.client.get(
        f"/contracts/{contract_id}/rule_events",
        headers=env.player_headers(actor, room),
    )


def _http_payload(env, room, contract_id, actor):
    resp = _http_rule_event(env, room, contract_id, actor)
    assert resp.status_code == 200, resp.text
    items = resp.json()["items"]
    assert len(items) == 1, items
    return items[0]["payload"]


def _crash_next_day(env, room, *, fail_call):
    """Run next_day with a one-shot state-save crash at ``fail_call``."""
    with env.use_room(room):
        service = BlueGoldScenarioService()
        original_save = service._save_state
        calls = {"n": 0}

        def flaky_save(state):
            calls["n"] += 1
            if calls["n"] == fail_call:
                raise RuntimeError("simulated next_day interruption")
            return original_save(state)

        service._save_state = flaky_save
        with pytest.raises(RuntimeError, match="simulated next_day interruption"):
            service.next_day()
        assert calls["n"] == fail_call
        return service.get_state()


def _inflow_id():
    return scenario_contract_id(SCENARIO_SEED, "next_day_inflow")


def _assert_failure_history(history):
    for role in ("bluegold", "bank"):
        text = history[role]["review_text"]
        assert "独立放款 18 万已到账" in text, (role, text)
        for wrong in ("未放款", "已按约清偿", "已清偿"):
            assert wrong not in text, (role, wrong, text)


# ---------------------------------------------------------------------------
# Path 1: loan disbursed before the repayment contract is signed
# ---------------------------------------------------------------------------


def test_independent_loan_before_signed_repayment_leaves_purchase_blocked(env):
    room = env.room
    contracts = _independent_contracts(env, room, pay_info=True)
    loan_id = contracts["loan"]["contract_id"]
    repay_id = contracts["repayment"]["contract_id"]
    close_id = contracts["closing"]["contract_id"]
    inflow_id = _inflow_id()

    assert _contract(env, room, loan_id)["status"] == "DRAFT"
    _disburse_loan(env, room, contracts)

    # The loan itself really paid out; the repayment promise remains a draft.
    assert _contract(env, room, loan_id)["status"] == "SETTLED"
    assert _contract(env, room, repay_id)["status"] == "DRAFT"
    assert _contract(env, room, close_id)["status"] == "DRAFT"
    assert _contract(env, room, inflow_id)["status"] == "DRAFT"
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bluegold"]) == LOAN + credits(62)
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bank"]) == credits(3)
    assert _cash_at(env, room, SELLER_ACCOUNT) == 0.0
    assert _cash_at(env, room, PROJECT_ACCOUNTS["logistics"]) == 0.0
    right = _right(env, room, D2_15)
    assert right["holder_id"] == SLOT_HOLDER and right["status"] == "ACTIVE"

    loan_payload = _one_rule_payload(env, room, loan_id, "r_loan")
    assert loan_payload["executed"] is True
    assert _ledger_for(env, room, loan_payload["settlement_event_id"]) == sorted(
        [
            ("project:bank", "CASH", "CASH", -LOAN),
            ("project:bluegold", "CASH", "CASH", LOAN),
        ]
    )
    assert _contract(env, room, repay_id)["rule_state"] == {}
    assert _cash_ledger_rows(env, room) == sorted(
        [
            ("project:bank", -credits(1)),
            ("project:broker", credits(1)),
            ("project:bank", -LOAN),
            ("project:bluegold", LOAN),
        ]
    )

    # The loan memo states the principal obligation; the unsigned repayment
    # draft references this loan as its funding gate.  The system does not
    # invent an executable repayment before that contract is signed/activated.
    with env.use_room(room):
        loan_record = get_contract_record(loan_id)
    assert "放款后购买是否发生不影响借款本金义务" in (loan_record.terms_json or "")
    with env.use_room(room):
        repay_terms = json.loads(get_contract_record(repay_id).terms_json)
        closing_terms = json.loads(get_contract_record(close_id).terms_json)
    assert loan_id in json.dumps(repay_terms, ensure_ascii=False)
    assert repay_id in json.dumps(closing_terms, ensure_ascii=False)

    # Closing is gated on repayment ACTIVE: even signed+activated it evaluates
    # false and moves neither cash nor the right.
    _sign_activate(env, room, close_id)
    _run(env, room, close_id)
    close_payload = _one_rule_payload(env, room, close_id, "r_close")
    assert close_payload["executed"] is False
    assert close_payload["reason"] == "condition false"
    assert _read_for(close_payload, f"contract.status:{repay_id}")["value"] == "DRAFT"
    assert _contract(env, room, close_id)["status"] == "ACTIVE"
    assert _contract(env, room, close_id)["rule_state"] == {}
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bluegold"]) == credits(80)
    assert _cash_at(env, room, SELLER_ACCOUNT) == 0.0
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bank"]) == credits(3)
    assert _cash_at(env, room, PROJECT_ACCOUNTS["logistics"]) == 0.0
    assert _right(env, room, D2_15)["holder_id"] == SLOT_HOLDER

    env.set_time(D3_12)
    final = env.next_day(room)
    assert final["phase"] == "finalized"
    assert final["outcome"]["project_succeeded"] is False
    assert final["outcome"]["independent_loan_received"] == LOAN
    assert final["outcome"]["seller_paid"] == 0.0
    assert final["outcome"]["old_project_loss_paid"] is False
    assert final["outcome"]["repayment_contract_status"] == "DRAFT"
    assert final["outcome"]["closing_contract_status"] == "TERMINATED"
    assert final["outcome"]["terminated_contracts"] == [close_id]
    assert _contract(env, room, loan_id)["status"] == "SETTLED"
    assert _contract(env, room, repay_id)["status"] == "DRAFT"
    assert _contract(env, room, close_id)["status"] == "TERMINATED"
    assert _contract(env, room, final["contracts"]["old_project_loss"])["status"] == "DEFAULTED"

    # Only the information fee and the disbursed loan moved.  The 4 万 old loss
    # cannot be paid from the bank's remaining 3 万 under all-or-nothing.
    _assert_balances(
        env,
        room,
        {
            "project:bluegold": credits(80),
            "project:bank": credits(3),
            "project:logistics": 0.0,
            "project:broker": credits(11),
            "external:seller": 0.0,
            "external:repayment": credits(88),
            "external:old_project": 0.0,
        },
        "path1 final",
    )
    assert _cash_ledger_rows(env, room) == sorted(
        [
            ("project:bank", -credits(1)),
            ("project:broker", credits(1)),
            ("project:bank", -LOAN),
            ("project:bluegold", LOAN),
        ]
    )
    assert _contract(env, room, repay_id)["rule_state"] == {}

    history = final["personal_history"]
    _assert_failure_history(history)
    assert "项目账户最终 80 万" in history["bluegold"]["review_text"]
    assert "项目账户最终 3 万" in history["bank"]["review_text"]
    assert "旧项目外部损失未从项目账户支付" in history["bank"]["review_text"]
    public_blob = _public_text(env, room) + "\n" + _chronicle_text(env, room)
    assert PUBLIC_RESULT_FAILURE_B in public_blob
    assert PUBLIC_NEXT_DAY_FAILURE in public_blob
    _assert_absent(
        public_blob,
        ("未放款", "已按约清偿", "已清偿", "独立放款"),
        "path1 public",
    )


# ---------------------------------------------------------------------------
# Path 2: project cancelled/abandoned after the independent loan settled
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "purchase_state",
    ["deadline_default", "activated_not_run", "closing_draft"],
)
def test_disbursed_loan_survives_abandoned_or_expired_purchase(env, purchase_state):
    room = env.room if purchase_state == "deadline_default" else env.new_room()
    contracts = _independent_contracts(env, room, pay_info=True)
    loan_id = contracts["loan"]["contract_id"]
    repay_id = contracts["repayment"]["contract_id"]
    close_id = contracts["closing"]["contract_id"]
    inflow_id = _inflow_id()

    _disburse_loan(env, room, contracts)
    _sign_activate_repayment(env, room, contracts)
    if purchase_state != "closing_draft":
        _sign_activate(env, room, close_id)
    if purchase_state == "deadline_default":
        env.set_time(DEADLINE)
        _run(env, room, close_id)
        assert _contract(env, room, close_id)["status"] == "DEFAULTED"

    env.set_time(D3_12)
    final = env.next_day(room)
    expected_closing = {
        "deadline_default": "DEFAULTED",
        "activated_not_run": "TERMINATED",
        "closing_draft": "DRAFT",
    }[purchase_state]
    expected_terminated = [close_id] if purchase_state == "activated_not_run" else []

    assert final["phase"] == "finalized"
    assert final["outcome"]["project_succeeded"] is False
    assert final["outcome"]["independent_loan_received"] == LOAN
    assert final["outcome"]["seller_paid"] == 0.0
    assert final["outcome"]["old_project_loss_paid"] is False
    assert final["outcome"]["repayment_contract_status"] == "ACTIVE"
    assert final["outcome"]["closing_contract_status"] == expected_closing
    assert final["outcome"]["terminated_contracts"] == expected_terminated

    # An already-disbursed loan stays SETTLED and the repayment obligation is
    # not terminated; only the purchase-side contract is closed/terminated.
    assert _contract(env, room, loan_id)["status"] == "SETTLED"
    assert _contract(env, room, repay_id)["status"] == "ACTIVE"
    assert _contract(env, room, close_id)["status"] == expected_closing
    assert _contract(env, room, inflow_id)["status"] == "DRAFT"
    assert _contract(env, room, final["contracts"]["old_project_loss"])["status"] == "DEFAULTED"
    assert (
        _contract(env, room, final["contracts"]["old_project_loss"])["rule_state"][
            "r_old_loss"
        ]["runs"]
        == 1
    )

    # No purchase cash/right moved; the 4 万 old loss cannot be paid from the
    # bank's remaining 3 万 (all-or-nothing, no partial payment).
    _assert_balances(
        env,
        room,
        {
            "project:bluegold": credits(80),
            "project:bank": credits(3),
            "project:logistics": 0.0,
            "project:broker": credits(11),
            "external:seller": 0.0,
            "external:repayment": credits(88),
            "external:old_project": 0.0,
        },
        f"path2 {purchase_state}",
    )
    assert _right(env, room, D2_15)["holder_id"] == SLOT_HOLDER
    assert _cash_ledger_rows(env, room) == sorted(
        [
            ("project:bank", -credits(1)),
            ("project:broker", credits(1)),
            ("project:bank", -LOAN),
            ("project:bluegold", LOAN),
        ]
    )

    closing_payloads = _rule_payloads(env, room, close_id, "r_close")
    if purchase_state == "deadline_default":
        assert len(closing_payloads) == 1
        payload = closing_payloads[0]
        assert payload["executed"] is True
        assert payload["transfer_evidence"]["fill_ratio"] == 0.0
        assert payload["transfer_evidence"]["scaled_legs"] == []
        assert _ledger_for(env, room, payload["settlement_event_id"]) == []
        assert _contract(env, room, close_id)["rule_state"]["r_close"]["runs"] == 1
    else:
        assert closing_payloads == []
        assert _contract(env, room, close_id)["rule_state"] == {}

    history = final["personal_history"]
    _assert_failure_history(history)
    assert "项目账户最终 80 万" in history["bluegold"]["review_text"]
    assert "项目账户最终 3 万" in history["bank"]["review_text"]
    assert "旧项目外部损失未从项目账户支付" in history["bank"]["review_text"]
    assert "未收到运力费" in history["logistics"]["review_text"]
    assert "尚未支付" not in history["broker"]["review_text"]  # info fee was paid
    assert "已收" in history["broker"]["review_text"]
    public_blob = _public_text(env, room) + "\n" + _chronicle_text(env, room)
    assert PUBLIC_RESULT_FAILURE_B in public_blob
    assert PUBLIC_NEXT_DAY_FAILURE in public_blob
    _assert_absent(
        public_blob,
        ("未放款", "已按约清偿", "已清偿", "独立放款", "旧项目"),
        f"path2 {purchase_state} public",
    )


def test_disbursed_loan_failure_pays_old_loss_when_bank_has_exact_funds(env):
    room = env.room
    contracts = _independent_contracts(env, room, pay_info=False)
    loan_id = contracts["loan"]["contract_id"]
    repay_id = contracts["repayment"]["contract_id"]
    close_id = contracts["closing"]["contract_id"]

    _disburse_loan(env, room, contracts)
    _sign_activate_repayment(env, room, contracts)
    _sign_activate(env, room, close_id)
    env.set_time(DEADLINE)
    _run(env, room, close_id)
    assert _contract(env, room, close_id)["status"] == "DEFAULTED"
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bank"]) == credits(4)

    env.set_time(D3_12)
    final = env.next_day(room)
    old_id = final["contracts"]["old_project_loss"]
    assert final["outcome"]["project_succeeded"] is False
    assert final["outcome"]["independent_loan_received"] == LOAN
    assert final["outcome"]["old_project_loss_paid"] is True
    assert final["outcome"]["repayment_contract_status"] == "ACTIVE"
    assert _contract(env, room, old_id)["status"] == "SETTLED"
    assert _contract(env, room, old_id)["rule_state"]["r_old_loss"]["runs"] == 1
    assert _contract(env, room, loan_id)["status"] == "SETTLED"
    assert _contract(env, room, repay_id)["status"] == "ACTIVE"

    # Bank had exactly 4 万 after the 18 万 loan (no info fee); the full old
    # loss 4 万 settles and the bank project account drops to 0 / BANKRUPT.
    _assert_balances(
        env,
        room,
        {
            "project:bluegold": credits(80),
            "project:bank": 0.0,
            "project:logistics": 0.0,
            "project:broker": credits(10),
            "external:seller": 0.0,
            "external:repayment": credits(88),
            "external:old_project": OLD_PROJECT_LOSS,
        },
        "exact old loss",
    )
    assert _status_at(env, room, PROJECT_ACCOUNTS["bank"]) == "BANKRUPT"
    assert _status_at(env, room, "user:bank") == "ACTIVE"
    assert _cash_ledger_rows(env, room) == sorted(
        [
            ("project:bank", -LOAN),
            ("project:bluegold", LOAN),
            ("project:bank", -OLD_PROJECT_LOSS),
            ("external:old_project", OLD_PROJECT_LOSS),
        ]
    )

    history = final["personal_history"]
    _assert_failure_history(history)
    assert "未确认情报费支付" in history["bluegold"]["review_text"]
    assert "未确认情报费支付" in history["bank"]["review_text"]
    assert "旧项目外部损失 4 万由外部市场结算，不计入蓝金债务" in history["bank"]["review_text"]
    assert "项目账户最终 0 万" in history["bank"]["review_text"]
    assert "尚未支付" in history["broker"]["review_text"]
    assert "已清偿" not in json.dumps(history, ensure_ascii=False)


def test_prefunded_seller_does_not_count_as_success_for_disbursed_loan(env):
    room = env.room
    contracts = _independent_contracts(env, room, pay_info=True)
    loan_id = contracts["loan"]["contract_id"]
    repay_id = contracts["repayment"]["contract_id"]
    close_id = contracts["closing"]["contract_id"]

    _disburse_loan(env, room, contracts)
    _sign_activate_repayment(env, room, contracts)
    # Seller already holds 80 万 from an unrelated transfer; the purchase never
    # happened, so the closing receipt is still zero.
    _legal_transfer(
        env,
        room,
        from_account=REPAYMENT_ACCOUNT,
        to_account=SELLER_ACCOUNT,
        amount=SELLER,
        actor="user:bank",
        title="prefunding the seller",
    )
    assert _contract(env, room, close_id)["status"] == "DRAFT"

    env.set_time(D3_12)
    final = env.next_day(room)
    assert final["outcome"]["project_succeeded"] is False
    assert final["outcome"]["seller_received"] == 0.0
    assert final["outcome"]["seller_paid"] == 0.0
    assert final["outcome"]["independent_loan_received"] == LOAN
    assert final["outcome"]["repayment_contract_status"] == "ACTIVE"
    assert _contract(env, room, close_id)["status"] == "DRAFT"
    assert _contract(env, room, loan_id)["status"] == "SETTLED"
    assert _contract(env, room, repay_id)["status"] == "ACTIVE"
    _assert_balances(
        env,
        room,
        {
            "project:bluegold": credits(80),
            "project:bank": credits(3),
            "external:seller": credits(80),  # prefunded, not closing receipt
            "external:repayment": credits(8),
            "external:old_project": 0.0,
        },
        "prefunded seller",
    )
    history = final["personal_history"]
    _assert_failure_history(history)
    assert "卖方收到 80 万" not in history["bluegold"]["review_text"]
    public_blob = _public_text(env, room) + "\n" + _chronicle_text(env, room)
    assert PUBLIC_RESULT_FAILURE_B in public_blob
    assert PUBLIC_RESULT_SUCCESS not in public_blob


def test_active_repayment_after_failed_purchase_waits_for_designated_inflow(env):
    room = env.room
    contracts = _independent_contracts(env, room, pay_info=True)
    repay_id = contracts["repayment"]["contract_id"]
    close_id = contracts["closing"]["contract_id"]
    _disburse_loan(env, room, contracts)
    _sign_activate_repayment(env, room, contracts)
    _sign_activate(env, room, close_id)
    env.set_time(DEADLINE)
    _run(env, room, close_id)
    env.set_time(D3_12)
    final = env.next_day(room)
    assert final["outcome"]["repayment_contract_status"] == "ACTIVE"
    assert final["outcome"]["project_succeeded"] is False
    assert _contract(env, room, close_id)["status"] == "DEFAULTED"

    before_ledger = _ledger_count(env, room)
    # A third party later puts 88 万 cash into the project account.
    _legal_transfer(
        env,
        room,
        from_account=REPAYMENT_ACCOUNT,
        to_account=PROJECT_ACCOUNTS["bluegold"],
        amount=INFLOW,
        actor="user:bank",
        title="unrelated cash after failed purchase",
    )
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bluegold"]) == credits(168)
    _run(env, room, repay_id)

    # Even with 88 万 cash and loan SETTLED, the ACTIVE repayment contract does
    # not pay because the designated inflow contract never settled.  This is the
    # current "missing designated inflow" boundary, not a silent debt rewrite.
    assert _contract(env, room, repay_id)["status"] == "ACTIVE"
    assert _contract(env, room, repay_id)["rule_state"] == {}
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bluegold"]) == credits(168)
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bank"]) == credits(3)
    assert _ledger_count(env, room) == before_ledger + 2
    assert _contract(env, room, _inflow_id())["status"] == "DRAFT"
    assert _cash_at(env, room, REPAYMENT_ACCOUNT) == 0.0
    payload = _one_rule_payload(env, room, repay_id, "r_repay")
    assert payload["executed"] is False and payload["reason"] == "condition false"
    assert _read_for(payload, "cash:project:bluegold")["value"] == credits(168)
    assert _read_for(payload, f"contract.status:{_inflow_id()}")["value"] == "DRAFT"
    assert "已按约清偿" not in _chronicle_text(env, room)


# ---------------------------------------------------------------------------
# Path 3: the operating inflow does not happen
# ---------------------------------------------------------------------------


def test_failed_designated_inflow_is_an_economic_breach_not_cured_by_retries(env):
    room = env.room
    _independent_closing(env, room)
    # Drain 40 万 from the external payer before next_day: only 48 万 remains.
    _legal_transfer(
        env,
        room,
        from_account=REPAYMENT_ACCOUNT,
        to_account=OLD_PROJECT_ACCOUNT,
        amount=credits(40),
        actor="user:bank",
        title="draining the designated inflow payer",
    )
    assert _cash_at(env, room, REPAYMENT_ACCOUNT) == credits(48)

    env.set_time(D3_12)
    final = env.next_day(room)
    inflow_id = final["contracts"]["next_day_inflow"]
    repay_id = final["contracts"]["repayment"]
    assert final["outcome"]["project_succeeded"] is True
    assert final["outcome"]["seller_received"] == SELLER
    assert final["outcome"]["next_day_inflow"] == 0.0
    assert final["outcome"]["loan_repaid"] == 0.0
    assert final["outcome"]["repayment_contract_status"] == "ACTIVE"
    assert _contract(env, room, inflow_id)["status"] == "DEFAULTED"
    assert _contract(env, room, inflow_id)["rule_state"]["r_inflow"]["runs"] == 1
    assert _contract(env, room, repay_id)["status"] == "ACTIVE"
    assert _contract(env, room, repay_id)["rule_state"] == {}

    inflow_payload = _one_rule_payload(env, room, inflow_id, "r_inflow")
    assert inflow_payload["executed"] is True
    assert inflow_payload["transfer_evidence"]["fill_ratio"] == 0.0
    assert inflow_payload["transfer_evidence"]["scaled_legs"] == []
    assert _ledger_for(env, room, inflow_payload["settlement_event_id"]) == []
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bluegold"]) == 0.0
    assert _cash_at(env, room, REPAYMENT_ACCOUNT) == credits(48)
    assert _cash_at(env, room, OLD_PROJECT_ACCOUNT) == credits(40)
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bank"]) == credits(1)

    history = final["personal_history"]
    public_blob = _public_text(env, room) + "\n" + _chronicle_text(env, room)
    assert PUBLIC_RESULT_SUCCESS in public_blob
    assert "指定经营回款尚未到账" in public_blob
    _assert_absent(public_blob, ("已按约清偿", "已清偿", "经营回款到账"), "failed inflow public")
    assert "次日经营回款 0 万，实际偿还银行 0 万" in history["bluegold"]["review_text"]
    assert "实际收回 0 万" in history["bank"]["review_text"]
    assert "已按约清偿" not in json.dumps(history, ensure_ascii=False)

    # Retrying next_day is idempotent; a defaulted inflow cannot be re-run.
    before = (_ledger_count(env, room), _event_count(env, room))
    again = env.next_day(room)
    assert again["phase"] == "finalized"
    assert again["outcome"] == final["outcome"]
    assert (_ledger_count(env, room), _event_count(env, room)) == before
    with env.use_room(room):
        with pytest.raises(ValueError, match="contract defaulted"):
            ContractService(SqliteEventStore()).run_rules(
                contract_id=inflow_id, actor_id=REPAYMENT_ACCOUNT
            )

    # Later replenishing the project account does not turn the failed inflow
    # into an operating receipt; repayment still refuses (inflow is DEFAULTED).
    _legal_transfer(
        env,
        room,
        from_account=REPAYMENT_ACCOUNT,
        to_account=PROJECT_ACCOUNTS["bluegold"],
        amount=credits(48),
        actor="user:bank",
        title="returning the remaining designated funds",
    )
    _legal_transfer(
        env,
        room,
        from_account=OLD_PROJECT_ACCOUNT,
        to_account=PROJECT_ACCOUNTS["bluegold"],
        amount=credits(40),
        actor="user:bank",
        title="returning the drained designated funds",
    )
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bluegold"]) == INFLOW
    _run(env, room, repay_id)
    assert _contract(env, room, repay_id)["status"] == "ACTIVE"
    assert _contract(env, room, repay_id)["rule_state"] == {}
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bank"]) == credits(1)
    cure_payload = _one_rule_payload(env, room, repay_id, "r_repay")
    assert cure_payload["executed"] is False
    assert _read_for(cure_payload, "cash:project:bluegold")["value"] == INFLOW
    assert _read_for(cure_payload, f"contract.status:{inflow_id}")["value"] == "DEFAULTED"


def test_technical_interruption_after_inflow_recovers_to_full_repayment(env):
    room = env.room
    contracts = _independent_closing(env, room)
    loan_id = contracts["loan"]["contract_id"]
    repay_id = contracts["repayment"]["contract_id"]
    env.set_time(D3_12)
    state = _crash_next_day(env, room, fail_call=2)  # crash after the inflow paid
    inflow_id = state["steps"]["next_day_inflow"]

    # Physical evidence: inflow paid once, repayment not yet triggered.
    assert _contract(env, room, inflow_id)["status"] == "SETTLED"
    assert _contract(env, room, repay_id)["status"] == "ACTIVE"
    assert _contract(env, room, repay_id)["rule_state"] == {}
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bluegold"]) == INFLOW
    assert _cash_at(env, room, REPAYMENT_ACCOUNT) == 0.0

    final = env.next_day(room)
    assert final["phase"] == "finalized"
    assert final["outcome"]["next_day_inflow"] == INFLOW
    assert final["outcome"]["loan_repaid"] == REPAY
    assert final["outcome"]["repayment_contract_status"] == "SETTLED"
    assert _contract(env, room, loan_id)["status"] == "SETTLED"
    assert _contract(env, room, repay_id)["status"] == "SETTLED"
    assert _contract(env, room, inflow_id)["status"] == "SETTLED"
    _assert_balances(env, room, _b1_expected_final(), "technical interruption recovered")
    # Inflow and repayment each appear exactly once in the ledger.
    inflow_payload = _one_rule_payload(env, room, inflow_id, "r_inflow")
    repay_payload = _one_rule_payload(env, room, repay_id, "r_repay")
    assert sorted(_ledger_for(env, room, inflow_payload["settlement_event_id"])) == sorted(
        [
            (REPAYMENT_ACCOUNT, "CASH", "CASH", -INFLOW),
            (PROJECT_ACCOUNTS["bluegold"], "CASH", "CASH", INFLOW),
        ]
    )
    assert sorted(_ledger_for(env, room, repay_payload["settlement_event_id"])) == sorted(
        [
            (PROJECT_ACCOUNTS["bluegold"], "CASH", "CASH", -REPAY),
            (PROJECT_ACCOUNTS["bank"], "CASH", "CASH", REPAY),
        ]
    )
    assert len(_all_ledger(env, room)) == 14  # 12 CASH + 2 RIGHT


# ---------------------------------------------------------------------------
# Path 4: partial / insufficient operating inflow (all-or-nothing)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("left_wan", [50.0, 40.0])
def test_partial_inflow_defaults_atomically_without_partial_repayment(env, left_wan):
    room = env.room
    _independent_closing(env, room)
    left = credits(left_wan)
    drain = INFLOW - left
    _legal_transfer(
        env,
        room,
        from_account=REPAYMENT_ACCOUNT,
        to_account=OLD_PROJECT_ACCOUNT,
        amount=drain,
        actor="user:bank",
        title="leaving an insufficient designated inflow",
    )
    assert _cash_at(env, room, REPAYMENT_ACCOUNT) == left

    env.set_time(D3_12)
    final = env.next_day(room)
    inflow_id = final["contracts"]["next_day_inflow"]
    repay_id = final["contracts"]["repayment"]
    assert final["outcome"]["project_succeeded"] is True
    assert final["outcome"]["seller_received"] == SELLER
    assert final["outcome"]["next_day_inflow"] == 0.0
    assert final["outcome"]["loan_repaid"] == 0.0
    assert final["outcome"]["repayment_contract_status"] == "ACTIVE"
    assert _contract(env, room, inflow_id)["status"] == "DEFAULTED"
    assert _contract(env, room, inflow_id)["rule_state"]["r_inflow"]["runs"] == 1
    assert _contract(env, room, repay_id)["status"] == "ACTIVE"
    assert _contract(env, room, repay_id)["rule_state"] == {}

    # AON: the whole 88 万 obligation defaults with zero movement, no partial 50/40 万.
    payload = _one_rule_payload(env, room, inflow_id, "r_inflow")
    assert payload["executed"] is True
    te = payload["transfer_evidence"]
    assert te["fill_ratio"] == 0.0
    assert te["raw_global_ratio"] == pytest.approx(left / INFLOW)
    assert te["global_ratio"] == 0.0
    assert te["scaled_legs"] == []
    assert len(te["availability"]) == 1
    avail = te["availability"][0]
    assert avail["from"] == REPAYMENT_ACCOUNT
    assert avail["asset_type"] == "CASH" and avail["symbol"] == "CASH"
    assert avail["required"] == INFLOW
    assert avail["available"] == left
    assert avail["ratio"] == pytest.approx(left / INFLOW)
    assert avail["reason"] == "insufficient_cash"
    assert te["shortfall_by_from"] == {REPAYMENT_ACCOUNT: {"CASH:CASH": INFLOW}}
    assert _ledger_for(env, room, payload["settlement_event_id"]) == []

    # No partial repayment and no automatic debt/recourse record was created.
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bluegold"]) == 0.0
    assert _cash_at(env, room, REPAYMENT_ACCOUNT) == left
    assert _cash_at(env, room, OLD_PROJECT_ACCOUNT) == drain
    assert _cash_at(env, room, PROJECT_ACCOUNTS["bank"]) == credits(1)
    assert _cash_at(env, room, SELLER_ACCOUNT) == SELLER
    assert _cash_at(env, room, PROJECT_ACCOUNTS["logistics"]) == FEE
    assert "old_project_loss" not in final["contracts"]
    assert "ordinary_sale" not in final["contracts"]
    assert len(_all_ledger(env, room)) == 12  # info 2 + loan 2 + closing 6 + drain 2

    history = final["personal_history"]
    public_blob = _public_text(env, room) + "\n" + _chronicle_text(env, room)
    assert PUBLIC_RESULT_SUCCESS in public_blob
    assert "指定经营回款尚未到账" in public_blob
    _assert_absent(public_blob, ("已按约清偿", "已清偿", "经营回款到账", "部分"), "partial public")
    assert "次日经营回款 0 万，实际偿还银行 0 万" in history["bluegold"]["review_text"]
    assert "实际收回 0 万" in history["bank"]["review_text"]
    assert "交割完成" in history["bank"]["review_text"]
    assert "已按约清偿" not in json.dumps(history, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Path 5: full repayment success (all three gates true)
# ---------------------------------------------------------------------------


def test_independent_b1_full_repayment_reconciles_once_and_replays(env):
    room = env.room
    run = _play_independent_b1(env, room)
    final = run["final"]
    outcome = final["outcome"]

    assert final["phase"] == "finalized"
    for key in ("info", "loan", "repayment", "closing", "next_day_inflow"):
        assert _contract(env, room, final["contracts"][key])["status"] == "SETTLED", key
    assert outcome["project_succeeded"] is True
    assert outcome["seller_received"] == SELLER
    assert outcome["seller_paid"] == SELLER
    assert outcome["independent_loan_received"] == LOAN
    assert outcome["next_day_inflow"] == INFLOW
    assert outcome["loan_repaid"] == REPAY
    assert outcome["repayment_contract_status"] == "SETTLED"

    _assert_balances(env, room, _b1_expected_final(), "independent B1 final")
    assert _cash_at(env, room, "project:bluegold") - PROJECT_INITIAL["project:bluegold"] == pytest.approx(
        credits(6)
    )
    assert _cash_at(env, room, "project:bank") - PROJECT_INITIAL["project:bank"] == pytest.approx(
        -credits(1)
    )
    assert _cash_at(env, room, "project:logistics") - PROJECT_INITIAL["project:logistics"] == pytest.approx(
        credits(2)
    )
    assert _cash_at(env, room, "project:broker") - PROJECT_INITIAL["project:broker"] == pytest.approx(
        credits(1)
    )

    # One executed rule per contract -> one settlement_event_id -> its exact
    # ledger posts, once.  No settlement id is aggregated twice, and no extra
    # ledger row exists outside these five settlements.
    specs = [
        (
            "info",
            "r_info_fee",
            [
                ("project:bank", "CASH", "CASH", -credits(1)),
                ("project:broker", "CASH", "CASH", credits(1)),
            ],
        ),
        (
            "loan",
            "r_loan",
            [
                ("project:bank", "CASH", "CASH", -LOAN),
                ("project:bluegold", "CASH", "CASH", LOAN),
            ],
        ),
        (
            "closing",
            "r_close",
            [
                ("project:bluegold", "CASH", "CASH", -SELLER),
                ("external:seller", "CASH", "CASH", SELLER),
                ("project:bank", "CASH", "CASH", -FEE),
                ("project:logistics", "CASH", "CASH", FEE),
                ("project:logistics", "RIGHT", SLOT_ID, -1.0),
                ("project:bluegold", "RIGHT", SLOT_ID, 1.0),
            ],
        ),
        (
            "next_day_inflow",
            "r_inflow",
            [
                ("external:repayment", "CASH", "CASH", -INFLOW),
                ("project:bluegold", "CASH", "CASH", INFLOW),
            ],
        ),
        (
            "repayment",
            "r_repay",
            [
                ("project:bluegold", "CASH", "CASH", -REPAY),
                ("project:bank", "CASH", "CASH", REPAY),
            ],
        ),
    ]
    settlement_ids = []
    expected_rows = []
    for key, rule_id, expected in specs:
        payload = _one_rule_payload(env, room, final["contracts"][key], rule_id)
        assert payload["executed"] is True and payload["evaluated"] is True
        sid = payload["settlement_event_id"]
        assert sid and sid not in settlement_ids, (key, sid)
        settlement_ids.append(sid)
        rows = sorted(_ledger_for(env, room, sid))
        assert rows == sorted(expected), (key, rows)
        expected_rows.extend(expected)
        assert _contract(env, room, final["contracts"][key])["rule_state"][rule_id]["runs"] == 1
    all_rows = _all_ledger(env, room)
    assert len(all_rows) == len(expected_rows) == 14
    assert {row[0] for row in all_rows} == set(settlement_ids)
    assert len([row for row in all_rows if row[2] == "CASH"]) == 12
    assert len([row for row in all_rows if row[2] == "RIGHT"]) == 2

    # Public and private reviews agree with actual payments and actual receipts.
    public_blob = _public_text(env, room) + "\n" + _chronicle_text(env, room)
    assert PUBLIC_RESULT_SUCCESS in public_blob
    assert PUBLIC_NEXT_DAY_SUCCESS in public_blob
    assert "相关借款已按约清偿" in public_blob
    _assert_absent(
        public_blob,
        ("旧项目", "4 万", "普通客户", "独立放款", *MARKERS.values()),
        "B1 independent public",
    )
    bg = _inbox_text(env, "user:bluegold", room)
    bank = _inbox_text(env, "user:bank", room)
    observer = _inbox_text(env, "user:observer", room)
    assert "独立放款 18 万已到账" in bg
    assert "次日经营回款 88 万，实际偿还银行 20 万" in bg
    assert "项目账户最终 68 万（较开局 6 万）" in bg
    assert "独立放款 18 万已到账" in bank
    assert "实际收回 20 万" in bank
    assert "旧项目" in bank and "4 万" in bank
    _assert_absent(
        bg,
        (
            "4 万",
            "普通客户",
            "3.5",
            "35000",
            MARKERS["bank"],
            MARKERS["logistics"],
            MARKERS["broker"],
        ),
        "B1 bg inbox",
    )
    _assert_absent(
        bank,
        (
            "普通客户",
            "3.5",
            "35000",
            MARKERS["bluegold"],
            MARKERS["logistics"],
            MARKERS["broker"],
        ),
        "B1 bank inbox",
    )
    _assert_absent(
        observer,
        ("密记", "私人复盘", "旧项目", "4 万", "独立放款", *MARKERS.values()),
        "B1 observer inbox",
    )
    assert PUBLIC_RESULT_SUCCESS in observer

    # Idempotent repeat + restart: no extra cash/news/ledger/events.
    balances_before = {
        account_id: _cash_at(env, room, account_id)
        for account_id in _b1_expected_final()
    }
    ledger_before = _ledger_count(env, room)
    events_before = _event_count(env, room)
    feed_before = [item["text"] for item in env.public_feed(room)]
    inbox_before = len(env.inbox("user:bluegold", room))
    again = env.next_day(room)
    assert again["phase"] == "finalized"
    assert again["outcome"] == outcome
    assert {
        account_id: _cash_at(env, room, account_id)
        for account_id in _b1_expected_final()
    } == balances_before
    assert _ledger_count(env, room) == ledger_before
    assert _event_count(env, room) == events_before
    assert [item["text"] for item in env.public_feed(room)] == feed_before
    assert len(env.inbox("user:bluegold", room)) == inbox_before

    env.rebuild_client()
    restored = env.state(room)
    assert restored["phase"] == "finalized"
    assert restored["outcome"] == outcome
    assert restored["personal_history"]["bluegold"]["review_text"] == final["personal_history"]["bluegold"]["review_text"]
    assert restored["personal_history"]["bank"]["review_text"] == final["personal_history"]["bank"]["review_text"]
    _assert_balances(env, room, _b1_expected_final(), "after restart")
    env.next_day(room)
    assert _ledger_count(env, room) == ledger_before
    assert _event_count(env, room) == events_before

    # Same initial state + same inputs replay to the same business result.
    replay_room = env.new_room()
    replay = _play_independent_b1(env, replay_room)
    assert _business_signature(env, room, run) == _business_signature(env, replay_room, replay)
