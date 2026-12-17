"""Bluegold next-day settlement, disclosure cutoffs and recovery (design 15)."""

import pytest

from ifrontier.services.economic_explain import explain_public_history
from test_bluegold_playthrough import (
    BlueGoldScenarioService, D2_15, D3_12, DEADLINE, PROJECT_ACCOUNTS,
    REPAYMENT_ACCOUNT, _cash, _complete_b1_closing, _contract, _find_contract,
    _inbox_text, _legal_transfer, _prepare_resolved, _public_text, _run,
    _sign_activate, _sign_activate_run, credits, env,
)


def test_independent_loan_survives_failed_purchase(env):
    room = env.room
    c = _prepare_resolved(env, room, pay_info=True, financing_mode="independent")
    env.set_time(DEADLINE)
    _sign_activate_run(env, room, c["loan"]["contract_id"])
    _sign_activate(env, room, c["repayment"]["contract_id"])
    _sign_activate_run(env, room, c["closing"]["contract_id"])
    env.set_time(D3_12)
    state = env.next_day(room)
    assert state["outcome"]["repayment_contract_status"] == "ACTIVE"
    assert state["outcome"]["independent_loan_received"] == credits(18)
    assert _cash(PROJECT_ACCOUNTS["bluegold"]) == credits(80)
    for role in ("bank", "bluegold"):
        history = state["personal_history"][role]
        assert "独立放款 18 万" in history["review_text"]
        assert "未放款" not in str(history["refused"])
        assert c["loan"]["contract_id"] in str(history["contracts"])


def test_unrelated_cash_after_closing_is_not_operating_receipt(env):
    room = env.room
    _complete_b1_closing(env, room)
    _legal_transfer(env, room, from_account=REPAYMENT_ACCOUNT,
                    to_account=PROJECT_ACCOUNTS["bluegold"], amount=credits(88),
                    actor="user:bank")
    cid = _find_contract(env.player_contracts("user:bluegold", room), "次日偿还")["contract_id"]
    _run(env, room, cid)
    assert _cash(PROJECT_ACCOUNTS["bluegold"]) == credits(88)
    assert _contract(env, room, cid)["status"] == "ACTIVE"


def test_failed_inflow_does_not_invent_repayment(env):
    room = env.room
    _complete_b1_closing(env, room)
    _legal_transfer(env, room, from_account=REPAYMENT_ACCOUNT,
                    to_account="external:customer", amount=credits(10), actor="user:bank")
    env.set_time(D3_12)
    state = env.next_day(room)
    assert state["outcome"]["project_succeeded"]
    assert state["outcome"]["next_day_inflow"] == 0
    assert state["outcome"]["loan_repaid"] == 0
    assert "已按约清偿" not in str(state["chronicle"])
    assert "收回 20 万" not in state["personal_history"]["bank"]["review_text"]
    assert "经营回款 88 万" not in state["personal_history"]["bluegold"]["review_text"]


def test_final_save_retry_publishes_once(env):
    room = env.room
    _complete_b1_closing(env, room)
    env.set_time(D3_12)
    with env.use_room(room):
        service = BlueGoldScenarioService()
        save = service._save_state

        def fail(state):
            if state.get("phase") == "finalized":
                raise RuntimeError("final save")
            save(state)

        service._save_state = fail
        with pytest.raises(RuntimeError, match="final save"):
            service.next_day()
    env.next_day(room)
    assert _public_text(env, room).count("卖方确认收到") == 1
    assert _inbox_text(env, "user:bank", room).count("银行私人复盘") == 1


def test_history_cutoff_uses_disclosure_time(env):
    room = env.room
    _complete_b1_closing(env, room)
    with env.use_room(room):
        before = explain_public_history(as_of=D2_15)
    env.set_time(D3_12)
    env.next_day(room)
    with env.use_room(room):
        assert explain_public_history(as_of=D2_15) == before
        assert "卖方确认收到" in explain_public_history(as_of=D3_12)["summary"]


def test_changed_external_draft_is_not_signed_by_host(env):
    from ifrontier.infra.sqlite.contracts import save_contract_terms
    from ifrontier.services.bluegold import scenario_contract_id

    room = env.room
    _complete_b1_closing(env, room)
    env.set_time(D3_12)
    with env.use_room(room):
        service = BlueGoldScenarioService()
        cid = scenario_contract_id(service.get_state()["seed"], "next_day_inflow")
        save_contract_terms(cid, {"rules": []})
        with pytest.raises(ValueError, match="unexpected operating inflow contract"):
            service.next_day()
        assert _cash(REPAYMENT_ACCOUNT) == credits(88)


def test_unpaid_information_fee_is_not_reported_as_paid(env):
    room = env.room
    c = _prepare_resolved(env, room, pay_info=False)
    _sign_activate(env, room, c["repayment"]["contract_id"])
    _sign_activate_run(env, room, c["closing"]["contract_id"])
    env.set_time(D3_12)
    history = env.next_day(room)["personal_history"]
    assert not history["broker"]["outcome"]["info_fee_paid"]
    for role in ("bank", "bluegold"):
        assert "未确认情报费支付" in history[role]["review_text"]


def test_interrupted_private_delivery_rolls_back_public_result(env, monkeypatch):
    room = env.room
    _complete_b1_closing(env, room)
    env.set_time(D3_12)
    with env.use_room(room):
        service = BlueGoldScenarioService()
        deliver = service._news.deliver_variant

        def interrupt(**kwargs):
            deliver(**kwargs)
            raise RuntimeError("after first delivery")

        monkeypatch.setattr(service._news, "deliver_variant", interrupt)
        with pytest.raises(RuntimeError, match="after first delivery"):
            service.next_day()
    assert "卖方确认收到" not in _public_text(env, room)
    assert "私人复盘" not in _inbox_text(env, "user:bluegold", room)
    env.next_day(room)
    assert _inbox_text(env, "user:bluegold", room).count("蓝金私人复盘") == 1
