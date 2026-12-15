import asyncio
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from ifrontier.infra.sqlite import db, ledger, schema
from ifrontier.services.victory_scheduler import VictoryScheduler


@pytest.fixture
def room(tmp_path, monkeypatch):
    room_id = str(uuid4())
    token = db.room_id_var.set(room_id)
    monkeypatch.setattr(db, "_get_db_path", lambda rid: tmp_path / f"{rid}.db")
    try:
        schema.init_schema()
        yield db.get_connection()
    finally:
        db.close_connection(room_id)
        db.room_id_var.reset(token)


def test_scheduler_skips_invalid_valuation_and_only_announces_transitions(room):
    for user in ["user:missing", "user:loser"]:
        ledger.create_account(user, "user", 100)
    with room:
        room.execute("INSERT INTO positions(account_id,symbol,quantity) VALUES('user:missing','MISSING',1)")

    send = AsyncMock()
    news = Mock()
    loop = VictoryScheduler(broadcaster=send, news_service=news, room_settings={"time_limit_seconds": 1})

    async def run():
        await loop._process_player_settlements()
        await loop._process_player_settlements()
        with room:
            room.execute("UPDATE accounts SET cash = 3000 WHERE account_id = 'user:loser'")
        await loop._process_player_settlements()

    asyncio.run(run())
    assert ledger.get_snapshot("user:missing").status == "ACTIVE"
    assert [call.args[0]["new_status"] for call in send.await_args_list] == ["BANKRUPT", "ACTIVE"]
    assert all(c.args[0]["event_type"] == "player.status_changed" for c in send.await_args_list)
    assert news.broadcast_system_news.call_count == 2


@pytest.mark.parametrize("simulated, expected", [(True, 1), (False, 0)])
def test_time_limit_never_forces_settlement_or_winner(simulated, expected):
    loop = VictoryScheduler(get_channel_size=AsyncMock(return_value=0), bypass_human_gate=simulated,
                            room_settings={"time_limit_seconds": 1})
    loop._victory_service.check_global_victory = Mock()
    loop._process_player_settlements = AsyncMock(side_effect=loop._stop.set)

    async def run():
        if not simulated:
            asyncio.get_running_loop().call_soon(loop._stop.set)
        await asyncio.wait_for(loop._run_loop(), 1)

    asyncio.run(run())
    assert loop._process_player_settlements.await_count == expected
    loop._victory_service.check_global_victory.assert_not_called()


@pytest.mark.parametrize("status", ["BANKRUPT", "SPECTATOR"])
def test_managed_accounts_cannot_write_when_out(room, status):
    from ifrontier.services.user_capabilities import UserCapabilityFacade

    ledger.create_account("user:restricted", "user", 100)
    with room:
        room.execute("UPDATE accounts SET status=? WHERE account_id='user:restricted'", (status,))
    agent = UserCapabilityFacade("restricted", Mock(), Mock(), Mock(), Mock())
    assert agent.get_account_snapshot().status == status
    with pytest.raises(PermissionError):
        agent.join_contract(contract_id="blocked")
    with pytest.raises(PermissionError):
        agent.broadcast_news(variant_id="blocked")
    with pytest.raises(PermissionError):
        agent.submit_limit_order(symbol="BLUEGOLD", side="BUY", price=10, quantity=1)
    assert not agent.contract_service.mock_calls and not agent.news_service.mock_calls


def test_blocked_player_cannot_join_or_enable_hosting_under_short_id(room):
    from fastapi import HTTPException
    from ifrontier.app import api

    ledger.create_account("user:restricted", "user", 100)
    for call in (api.contract_join("c", api.ContractJoinRequest(joiner="restricted")),
                 api.hosting_enable("restricted")):
        with pytest.raises(HTTPException) as error:
            asyncio.run(call)
        assert error.value.status_code == 403
    assert ledger.get_snapshot("user:restricted").cash == 100
