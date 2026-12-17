"""正式房间生命周期与信息经济基础设施回归（设计/23 §2、§4）。

本文件只使用 ``room_scenario_support.RoomTestEnv`` 提供的隔离真实房间：

* 开房、重开、停房走真实 ``RoomManager``（经 ``/rooms``、``/rooms/{id}/activate``、
  ``/rooms/{id}/close``），真实启动/停止全部生产调度器；
* 默认认证机构由 ``RoomEngine.initialize_db`` 在正式房间初始化中创建，测试
  不调用任何初始化函数，也不直接改表；
* 受控房间时钟沿用生产持久化锚点与 ``IF_GAME_NOW_UTC``；暂停/恢复/调速走
  真实 ``/admin/clock/*`` 管理路由；
* 认证、合约付款等由生产调度（``ContractRuleScheduler`` 内先认证 tick、
  后合约规则批）自动推进，测试只轮询 DB/HTTP 条件，不直接调用服务 tick。

覆盖：
1. 默认机构存在、零余额、无铸币、经济时刻正确、重复启动/重开幂等；
2. 零保证金钱包不能凭空担保（真实出资约束）；
3. 暂停/恢复/加速的连续性与重启持久化；
4. 两房相同玩家号与相同业务编号的账本、认证、合约、令牌隔离；
5. 停房后无后台回调（到期哨兵 + 真实生产调度已处理过该合约），另一房继续推进，
   重开后到期合约只执行一次；
6. 默认机构经 HTTP 委托，生产调度在截止时刻自动签发 NO_OBJECTION 声明。
"""
from __future__ import annotations

import json
import time
from datetime import timedelta
from pathlib import Path
from typing import Any, Mapping

import pytest

from attestation_fixture import T1, T2, T2_5, base_request
from room_scenario_support import (
    DAY,
    EPOCH,
    day,
    iso,
    parse_dt,
    room_env,
)

REAL_DATA_ROOMS = Path(__file__).resolve().parents[1] / "data" / "rooms"
DEFAULT_SERVICES = ("registry:default", "registry:review")
DEFAULT_ACCOUNTS = (
    "registry:default:bond",
    "registry:default:operating",
    "registry:review:operating",
    "registry:review:bond",
)


def _at(seconds: float):
    """``EPOCH + seconds`` (matches old fixtures' ``_at`` helper)."""

    return EPOCH + timedelta(seconds=float(seconds))


# ---------------------------------------------------------------------------
# HTTP helpers (all economic effects go through the app entrypoints)
# ---------------------------------------------------------------------------


def _cash_transfer(frm: str, to: str, quantity: float) -> dict[str, Any]:
    return {
        "from": frm,
        "to": to,
        "asset_type": "CASH",
        "symbol": "CASH",
        "quantity": float(quantity),
    }


def _create_rule_contract(
    env,
    room: str,
    *,
    payer: str,
    payee: str,
    amount: float,
    title: str,
    schedule: Mapping[str, Any],
) -> str:
    """Create/sign/activate a RULES contract through real HTTP routes.

    No ``run_rules`` / ``settle`` call is made: the production rule scheduler is
    the only thing that executes the rule.
    """

    body = {
        "actor_id": payer,
        "kind": "RULES",
        "title": title,
        "terms": {
            "rules": [
                {
                    "rule_id": "r1",
                    "schedule": dict(schedule),
                    "condition": True,
                    "actions": {"transfers": [_cash_transfer(payer, payee, amount)]},
                }
            ]
        },
        "parties": [payer, payee],
        "required_signers": [payer, payee],
        "trigger_policy": {
            "run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "SCHEDULED"}
        },
    }
    created = env.request("POST", "/contracts/create", room=room, actor=payer, json=body)
    contract_id = created.json()["contract_id"]
    for signer in (payer, payee):
        env.request(
            "POST",
            f"/contracts/{contract_id}/sign",
            room=room,
            actor=signer,
            json={"signer": signer},
        )
    env.request(
        "POST",
        f"/contracts/{contract_id}/activate",
        room=room,
        actor=payer,
        json={"actor_id": payer},
    )
    return contract_id


def _create_attestation_case(
    env,
    room: str,
    *,
    actor: str,
    request_key: str,
    request: Mapping[str, Any],
    accept_key: str | None = None,
) -> dict[str, Any]:
    """Create a default-agency case through the real HTTP request/accept flow."""

    created = env.request(
        "POST",
        "/information/attestation/requests",
        room=room,
        actor=actor,
        json={
            "service_id": "registry:default",
            "request": dict(request),
            "request_key": request_key,
        },
    )
    body = created.json()
    assert body["status"] == "OFFERED", body
    accepted = env.request(
        "POST",
        f"/information/attestation/requests/{body['quote_id']}/accept",
        room=room,
        actor=actor,
        json={"request_key": accept_key or f"{request_key}-accept"},
    )
    result = accepted.json()
    assert result["case_id"], result
    return {"quote_id": body["quote_id"], "case_id": result["case_id"], "accept": result}


def _wait_contract_scanned(
    env,
    room: str,
    *,
    min_candidates: int = 1,
    timeout: float = 25.0,
) -> dict[str, Any]:
    """Wait until the production contract scheduler processed active rules."""

    def _check() -> dict[str, Any] | None:
        engine = env.engine(room)
        stats = getattr(engine.contract_scheduler, "last_tick_stats", {}) or {}
        if int(stats.get("candidates") or 0) >= int(min_candidates):
            att = stats.get("attestation") or {}
            if att.get("ok") is True:
                return stats
        return None

    return env.wait_until(
        _check,
        timeout=timeout,
        description=f"production contract scheduler batch (candidates>={min_candidates}) in room {room}",
    )


def _wait_attestation_cycle_at(
    env,
    room: str,
    when: str,
    *,
    timeout: float = 25.0,
) -> dict[str, Any]:
    """Wait until the production attestation tick ran at logical instant ``when``."""

    target = parse_dt(when).isoformat()

    def _check() -> dict[str, Any] | None:
        engine = env.engine(room)
        stats = getattr(engine.contract_scheduler, "last_attestation_stats", {}) or {}
        if stats.get("ok") is True and str(stats.get("now")) == target:
            return stats
        return None

    return env.wait_until(
        _check,
        timeout=timeout,
        description=f"production attestation cycle at {target} in room {room}",
    )


# ---------------------------------------------------------------------------
# 1. Open room, default world, repeated start/stop, zero-balance guarantee rule
# ---------------------------------------------------------------------------


def test_open_room_initializes_zero_balance_default_world_and_is_idempotent(room_env):
    env = room_env
    room = env.create_room(tag="life")
    rec = env.record(name="room-lifecycle-open", room=room)
    rec.step(
        actor="system",
        action="通过 POST /rooms 开房（真实 RoomManager.start_room + 全部生产调度器）",
        via="POST /rooms",
        channel="player",
        result=room,
    )

    try:
        # ── real isolation: files live under tmp_path, not backend/data ──
        room_dir = env.rooms_dir / room
        assert (room_dir / "ledger.db").exists()
        assert (room_dir / "meta.json").exists()
        assert not (REAL_DATA_ROOMS / room).exists()
        assert env.default_dir.exists() and not any(env.default_dir.iterdir())
        assert not env.engine(room) is None

        # ── production schedulers and shared room services are really running ──
        state = env.assert_production_schedulers_running(room)
        env.assert_attestation_wired(room)
        for scheduler_name in (
            "contract_scheduler",
            "news_scheduler",
            "market_session_scheduler",
            "market_maker_scheduler",
            "hosting_scheduler",
            "victory_scheduler",
        ):
            assert state[scheduler_name]["task_done"] is False

        # ── default certification world (created by RoomEngine.initialize_db) ──
        services = env.query(
            room,
            "SELECT service_id, kind, status, controller_id, created_at, updated_at "
            "FROM attestation_services ORDER BY service_id",
        )
        assert [s["service_id"] for s in services] == list(DEFAULT_SERVICES)
        by_id = {s["service_id"]: s for s in services}
        assert by_id["registry:default"]["kind"] == "DEFAULT_NPC"
        assert by_id["registry:review"]["kind"] == "DEFAULT_REVIEWER"
        assert all(s["status"] == "ACTIVE" for s in services)
        assert all(s["controller_id"] == s["service_id"] for s in services)
        assert all(parse_dt(s["created_at"]) == EPOCH for s in services)

        account_rows = env.query(
            room,
            "SELECT account_id, owner_type, cash FROM accounts WHERE account_id LIKE 'registry:%' "
            "ORDER BY account_id",
        )
        assert [r["account_id"] for r in account_rows] == sorted(DEFAULT_ACCOUNTS)
        assert all(float(r["cash"]) == 0.0 for r in account_rows)
        assert all(r["owner_type"] == "service" for r in account_rows)

        registered = env.events(room, member="attestation.service_registered")
        assert len(registered) == 2
        assert {e["payload"]["service_id"] for e in registered} == set(DEFAULT_SERVICES)
        assert all(parse_dt(e["occurred_at"]) == EPOCH for e in registered)
        assert env.count(room, "attestation_adapter_calls") == 0
        assert env.count(room, "attestation_quotes") == 0
        assert env.count(room, "attestation_cases") == 0

        # ── default institutions are readable over authenticated HTTP ──
        env.setup_players(room, {"user:observer": 10_000.0})
        listed = env.request(
            "GET", "/information/attestation/services", room=room, actor="user:observer"
        ).json()
        assert [item["service_id"] for item in listed["items"]] == list(DEFAULT_SERVICES)
        rec.step(
            actor="user:observer",
            action="读取默认核验官与独立复核席",
            via="GET /information/attestation/services",
            channel="player",
            result=f"{len(listed['items'])} services; balances zero",
        )

        # ── zero bond cannot silently mint a guarantee (real funding rule) ──
        guarantee_request = base_request(
            mode="NO_OBJECTION",
            obs_start=T1,
            obs_end=T2,
            subject_id="user:subject",
            object_ref="contract:zero-bond-probe",
            fee=0.0,
            guarantee_limit=5_000.0,
            challenge_window_seconds=300,
        )
        refused = env.request(
            "POST",
            "/information/attestation/requests",
            room=room,
            actor="user:observer",
            expect=409,
            json={
                "service_id": "registry:default",
                "request": guarantee_request,
                "request_key": "zero-bond-guarantee",
            },
        )
        assert "capacity" in refused.text.lower() or "bond" in refused.text.lower()
        # The failed auto-offer rolled back the quote and created no case/money.
        assert env.count(room, "attestation_quotes") == 0
        assert env.count(room, "attestation_cases") == 0
        assert env.count(room, "attestation_bond_reservations") == 0
        assert all(env.cash(room, account) == 0.0 for account in DEFAULT_ACCOUNTS)
        assert env.count(room, "attestation_adapter_calls") == 0
        rec.step(
            actor="user:observer",
            action="尝试用零余额默认机构担保 5,000（真实出资约束）",
            via="POST /information/attestation/requests (fake/default agency auto-offer)",
            channel="player",
            result="HTTP 409 bond capacity; 0 quote, 0 case, 0 reservation, no minted cash",
        )

        # ── production attestation cycle genuinely runs (no direct tick) ──
        tick = env.wait_for_attestation_tick(room, timeout=25)
        assert tick["ok"] is True and tick["errors"] == 0
        assert tick["adapter_calls"] == 0
        rec.step(
            actor="system",
            action="生产合约/认证调度完成一个真实经济周期",
            via="ContractRuleScheduler._run_attestation_cycle -> AttestationService.tick(now=None)",
            channel="service",
            result=f"ok, now={tick.get('now')}, adapter_calls={tick.get('adapter_calls', 0)}",
        )

        # ── repeated start is idempotent: no duplicate engine/world rows ──
        engine = env.engine(room)
        env.request(
            "POST",
            "/rooms",
            room=room,
            json={"room_id": room, "player_id": "user:observer", "name": room},
        )
        env.request(
            "POST",
            f"/rooms/{room}/activate",
            room=room,
            json={},
        )
        assert env.engine(room) is engine
        assert room_engine_active(room) is True
        assert env.count(room, "attestation_services") == 2
        assert env.count(room, "attestation_quotes") == 0
        assert env.count(room, "attestation_cases") == 0
        assert len(env.events(room, member="attestation.service_registered")) == 2
        assert len(env.query(room, "SELECT * FROM accounts WHERE account_id LIKE 'registry:%'")) == 4
        rec.step(
            actor="system",
            action="重复 POST /rooms 与 /rooms/{id}/activate（已激活房间）",
            via="POST /rooms; POST /rooms/{id}/activate",
            channel="system",
            result="same engine instance; services=2; no duplicate events/accounts",
        )

        # ── stop → idempotent stop → reopen: world rows are not re-created ──
        env.stop_room(room)
        env.assert_stopped(room, engine)
        env.stop_room_direct(room)  # real RoomManager.stop_room on an inactive room
        assert room_engine_active(room) is False
        env.start_room(room)
        env.assert_production_schedulers_running(room)
        env.assert_attestation_wired(room)
        assert env.count(room, "attestation_services") == 2
        assert len(env.events(room, member="attestation.service_registered")) == 2
        account_ids_after = [
            r["account_id"]
            for r in env.query(
                room,
                "SELECT account_id FROM accounts WHERE account_id LIKE 'registry:%' ORDER BY account_id",
            )
        ]
        assert account_ids_after == sorted(DEFAULT_ACCOUNTS)
        assert all(env.cash(room, account) == 0.0 for account in DEFAULT_ACCOUNTS)
        reopened_tick = env.wait_for_attestation_tick(room, timeout=25)
        assert reopened_tick["ok"] is True and reopened_tick["errors"] == 0
        rec.step(
            actor="system",
            action="停房（真实 stop_room + 幂等 stop）、重开（真实 start_room）并再跑一个经济周期",
            via="POST /rooms/{id}/close; RoomManager.stop_room; POST /rooms/{id}/activate",
            channel="system",
            result="default world rows unchanged (2 services, 4 zero-balance accounts, 2 events)",
        )

        env.assert_real_data_untouched()
        docs = rec.save()
        assert Path(docs["markdown"]).exists() and Path(docs["json"]).exists()
    finally:
        rec.extra(
            "断言要点",
            {
                "默认机构": ["registry:default", "registry:review"],
                "默认账户零余额": list(DEFAULT_ACCOUNTS),
                "无铸币": "5,000 担保在零 bond 下 HTTP 409，quote/case/reservation 均 0",
                "真实启动/停止": "POST /rooms、/activate、/close 经真实 RoomManager",
            },
        )


def room_engine_active(room: str) -> bool:
    from ifrontier.app.room_engine import room_manager

    return bool(room_manager.is_room_active(room))


# ---------------------------------------------------------------------------
# 2. Pause / resume / speed continuity and restart persistence
# ---------------------------------------------------------------------------


def test_pause_resume_speed_and_restart_persist_room_clock(room_env):
    env = room_env
    room = env.create_room(tag="clock")
    env.setup_players(room, {"user:observer": 10_000.0})
    rec = env.record(name="room-lifecycle-clock", room=room)

    try:
        env.set_real_now(EPOCH)
        env.set_clock(room, EPOCH)
        assert env.clock_state(room)["logical_now_utc"] == EPOCH.isoformat()

        # Pause via real admin route: wall time passing must not move the room.
        paused = env.pause_clock(room)
        assert paused["paused"] is True
        assert parse_dt(paused["logical_now_utc"]) == EPOCH
        env.set_real_now(_at(600))
        frozen = env.clock_state(room)
        assert frozen["paused"] is True
        assert parse_dt(frozen["logical_now_utc"]) == EPOCH
        again = env.pause_clock(room)  # idempotent
        assert again["paused"] is True and parse_dt(again["logical_now_utc"]) == EPOCH
        rec.step(
            actor="system",
            action="暂停房间时钟，现实时间 +600s",
            via="POST /admin/clock/pause",
            channel="system",
            result="paused=True, logical=09:00:00 unchanged",
        )

        # Resume excludes the paused real duration.
        resumed = env.resume_clock(room)
        assert resumed["paused"] is False
        assert parse_dt(resumed["logical_now_utc"]) == EPOCH
        env.set_real_now(_at(610))
        assert parse_dt(env.clock_state(room)["logical_now_utc"]) == _at(10)
        rec.step(
            actor="system",
            action="恢复时钟，现实时间到 +610s",
            via="POST /admin/clock/resume",
            channel="system",
            result="paused=False, logical=09:00:10（不补算冻结期）",
        )

        # 1x → 4x: switch instant is continuous, then logical time advances 4x.
        sped = env.set_clock_speed(room, 4.0)
        assert sped["time_speed_multiplier"] == pytest.approx(4.0)
        assert parse_dt(sped["logical_now_utc"]) == _at(10)
        env.set_real_now(_at(620))
        at_speed = env.clock_state(room)
        assert parse_dt(at_speed["logical_now_utc"]) == _at(50)
        rec.step(
            actor="system",
            action="调速到 4x 后现实时间 +10s",
            via="POST /admin/clock/speed",
            channel="system",
            result="logical=09:00:50（10s 逻辑 + 10s 现实×4）",
        )

        # Pause again and restart the server (stop all rooms + fresh client).
        env.pause_clock(room)
        env.restart_server()
        env.assert_production_schedulers_running(room)
        env.assert_attestation_wired(room)
        after_restart = env.clock_state(room)
        assert after_restart["paused"] is True
        assert after_restart["time_speed_multiplier"] == pytest.approx(4.0)
        assert parse_dt(after_restart["logical_now_utc"]) == _at(50)
        rec.step(
            actor="system",
            action="暂停中重启服务（停房 + 重建 TestClient + /rooms/{id}/activate）",
            via="env.restart_server() -> POST /rooms/{id}/close + POST /rooms/{id}/activate",
            channel="system",
            result="paused=True, speed=4x, logical=09:00:50 持久化",
        )

        # Frozen across restart; real time moving must not thaw or advance it.
        env.set_real_now(_at(700))
        assert parse_dt(env.clock_state(room)["logical_now_utc"]) == _at(50)
        resumed_after = env.resume_clock(room)
        assert resumed_after["paused"] is False
        assert parse_dt(resumed_after["logical_now_utc"]) == _at(50)
        env.set_real_now(_at(710))
        assert parse_dt(env.clock_state(room)["logical_now_utc"]) == _at(90)
        rec.step(
            actor="system",
            action="重启后暂停跨现实时间保持冻结，再恢复并现实 +10s",
            via="POST /admin/clock/resume",
            channel="system",
            result="logical=09:01:30（50s + 10s×4）",
        )

        # Admin clock read + admin-token enforcement on the real routes.
        state_resp = env.request("GET", "/admin/clock", room=room, admin=True)
        assert parse_dt(state_resp.json()["logical_now_utc"]) == _at(90)
        denied = env.client.get("/admin/clock", headers={"X-Room-Id": room})
        assert denied.status_code == 403
        assert env.request("GET", "/admin/clock", room=room, admin=False, expect=403).status_code == 403

        # Back to 1x: continuous at the switch instant, then 1:1 real time.
        env.set_clock_speed(room, 1.0)
        assert parse_dt(env.clock_state(room)["logical_now_utc"]) == _at(90)
        env.set_real_now(_at(720))
        assert parse_dt(env.clock_state(room)["logical_now_utc"]) == _at(100)
        rec.step(
            actor="system",
            action="切回 1x 并现实 +10s",
            via="POST /admin/clock/speed",
            channel="system",
            result="logical=09:01:40（连续，不倒退）",
        )

        env.assert_real_data_untouched()
        docs = rec.save()
        assert Path(docs["markdown"]).exists()
    finally:
        rec.extra(
            "时钟锚点说明",
            "受控逻辑时刻通过房间 meta 的 game_time / game_clock_anchor_* 字段设置；"
            "暂停/恢复/调速均调用生产 /admin/clock/* 路由。测试不调用任何认证/合约服务。",
        )


# ---------------------------------------------------------------------------
# 3. Two rooms with the same players and same business request keys are isolated
# ---------------------------------------------------------------------------


def test_two_rooms_isolate_same_players_business_keys_and_clocks(room_env):
    env = room_env
    room_a = env.create_room(tag="iso-a")
    room_b = env.create_room(tag="iso-b")
    rec = env.record(name="room-lifecycle-isolation", room=room_a)

    try:
        funding = {
            "user:jia": 2_000_000.0,
            "user:yi": 6_000_000.0,
            "user:b": 500_000.0,
        }
        for room in (room_a, room_b):
            env.setup_players(room, funding)
        env.set_real_now(EPOCH)
        for room in (room_a, room_b):
            env.set_clock(room, EPOCH)

        # Same business request key + same request body in both rooms.
        request = base_request(
            mode="NO_OBJECTION",
            obs_start=T1,
            obs_end=T2,
            subject_id="user:subject",
            object_ref="business:same-key-001",
            fee=0.0,
            guarantee_limit=0.0,
            challenge_window_seconds=300,
        )
        cases: dict[str, str] = {}
        quotes: dict[str, str] = {}
        for room in (room_a, room_b):
            result = _create_attestation_case(
                env,
                room,
                actor="user:jia",
                request_key="same-business-key-001",
                request=request,
                accept_key="same-business-accept-001",
            )
            cases[room] = result["case_id"]
            quotes[room] = result["quote_id"]
        assert cases[room_a] != cases[room_b]
        assert quotes[room_a] != quotes[room_b]
        assert env.count(room_a, "attestation_quotes") == 1
        assert env.count(room_b, "attestation_quotes") == 1
        assert env.count(room_a, "attestation_cases") == 1
        assert env.count(room_b, "attestation_cases") == 1

        # Replaying the same key in room A is idempotent and does not touch B.
        replay = env.request(
            "POST",
            "/information/attestation/requests",
            room=room_a,
            actor="user:jia",
            json={
                "service_id": "registry:default",
                "request": request,
                "request_key": "same-business-key-001",
            },
        ).json()
        # The app-level idempotency guard replays the first response for the
        # same key+payload; it must not create a second quote/case.
        assert replay["quote_id"] == quotes[room_a]
        assert env.count(room_a, "attestation_quotes") == 1
        assert env.count(room_b, "attestation_quotes") == 1
        assert env.count(room_a, "attestation_cases") == 1

        # Tokens are room-bound: A's token cannot read B's case/case list.
        token_a = env.token(room_a, "user:jia")
        cross = env.client.get(
            f"/information/attestation/cases/{cases[room_b]}",
            headers={"X-Room-Id": room_b, "X-Player-Token": token_a},
        )
        assert cross.status_code == 401
        own_a = env.request(
            "GET", f"/information/attestation/cases/{cases[room_a]}", room=room_a, actor="user:jia"
        ).json()
        own_b = env.request(
            "GET", f"/information/attestation/cases/{cases[room_b]}", room=room_b, actor="user:jia"
        ).json()
        assert own_a["case"]["case_id"] == cases[room_a]
        assert own_b["case"]["case_id"] == cases[room_b]
        assert own_a["case"]["object_ref"] == own_b["case"]["object_ref"] == "business:same-key-001"
        rec.step(
            actor="user:jia",
            action="两房用相同玩家号、相同 request_key 分别委托默认机构（NO_OBJECTION）",
            via="POST /information/attestation/requests + /accept",
            channel="player",
            result=f"case_a={cases[room_a]} case_b={cases[room_b]}（互不相同）",
        )

        # Same players + same contract title/terms in both rooms, distinct IDs.
        contract_a = _create_rule_contract(
            env,
            room_a,
            payer="user:jia",
            payee="user:yi",
            amount=1_000.0,
            title="同一业务编号的付款合约",
            schedule={
                "type": "interval",
                "interval_seconds": 60,
                "max_runs": 1,
                "first_run": "after_interval",
            },
        )
        contract_b = _create_rule_contract(
            env,
            room_b,
            payer="user:jia",
            payee="user:yi",
            amount=1_000.0,
            title="同一业务编号的付款合约",
            schedule={
                "type": "interval",
                "interval_seconds": 60,
                "max_runs": 1,
                "first_run": "after_interval",
            },
        )
        assert contract_a != contract_b
        assert env.cash(room_a, "user:yi") == 6_000_000.0
        assert env.cash(room_b, "user:yi") == 6_000_000.0
        _wait_contract_scanned(env, room_a, min_candidates=1)
        _wait_contract_scanned(env, room_b, min_candidates=1)
        assert env.rule_events(room_a, contract_a) == []
        assert env.rule_events(room_b, contract_b) == []

        # Advance only room A to the due instant: only A pays; B stays untouched.
        env.set_clock(room_a, _at(60))
        env.wait_for_event(room_a, "CONTRACT_RULE_EXECUTED", contract_id=contract_a, timeout=25)
        assert env.cash(room_a, "user:yi") == 6_001_000.0
        assert env.cash(room_b, "user:yi") == 6_000_000.0
        assert env.contract(room_a, contract_a)["status"] == "SETTLED"
        assert env.contract(room_b, contract_b)["status"] == "ACTIVE"
        assert env.rule_events(room_b, contract_b) == []
        assert env.clock_state(room_b)["logical_now_utc"] == EPOCH.isoformat()
        assert env.events(room_b, contract_id=contract_a) == []
        rec.step(
            actor="system",
            action="仅推进 A 房逻辑时钟到 +60s（B 房仍 09:00）",
            via="受控房间锚点 + 生产合约调度",
            channel="service",
            result="A 付款 1,000 且 SETTLED；B 现金/合约/事件不变",
        )

        # Advance only room A to the challenge deadline: only A issues a claim.
        env.set_clock(room_a, T2_5)
        claims_a = env.wait_for_claim_count(room_a, 1, case_id=cases[room_a], timeout=25)
        assert len(claims_a) == 1 and claims_a[0]["conclusion"] == "DEFAULT_PASS"
        assert env.count(room_b, "attestation_claims") == 0
        assert env.query(
            room_b, "SELECT status FROM attestation_cases WHERE case_id = ?", (cases[room_b],)
        )[0]["status"] == "OPEN"
        rec.step(
            actor="system",
            action="仅推进 A 房到挑战截止 11:05",
            via="生产认证 tick（随合约调度周期）",
            channel="service",
            result="A 签发 DEFAULT_PASS；B 无声明且案件仍 OPEN",
        )

        # B still works on its own clock: due payment then deadline claim.
        env.set_clock(room_b, _at(60))
        env.wait_for_event(room_b, "CONTRACT_RULE_EXECUTED", contract_id=contract_b, timeout=25)
        assert env.cash(room_b, "user:yi") == 6_001_000.0
        assert env.cash(room_a, "user:yi") == 6_001_000.0
        env.set_clock(room_b, T2_5)
        claims_b = env.wait_for_claim_count(room_b, 1, case_id=cases[room_b], timeout=25)
        assert len(claims_b) == 1 and claims_b[0]["conclusion"] == "DEFAULT_PASS"
        assert env.count(room_a, "attestation_claims") == 1
        assert claims_a[0]["claim_id"] != claims_b[0]["claim_id"]
        rec.step(
            actor="system",
            action="推进 B 房到 +60s 与 11:05",
            via="生产调度",
            channel="service",
            result="B 付款一次并签发自己的 DEFAULT_PASS；A 声明数仍为 1",
        )

        # No cross-room events/ledger: each room only references its own contract.
        assert env.events(room_a, contract_id=contract_b) == []
        assert env.events(room_b, contract_id=contract_a) == []
        for room in (room_a, room_b):
            assert env.cash(room, "user:jia") == 2_000_000.0 - 1_000.0

        env.assert_real_data_untouched()
        rec.extra(
            "隔离核对",
            {
                "same_players": sorted(funding),
                "same_business_key": "same-business-key-001",
                "same_contract_title": "同一业务编号的付款合约",
                "case_a": cases[room_a],
                "case_b": cases[room_b],
                "contract_a": contract_a,
                "contract_b": contract_b,
                "claims_a": claims_a,
                "claims_b": claims_b,
            },
        )
        docs = rec.save()
        assert Path(docs["markdown"]).exists()
    finally:
        rec.extra("房间", {"A": room_a, "B": room_b})


# ---------------------------------------------------------------------------
# 4. Stopped room produces no callbacks (due-contract sentinel); other room runs;
#    reopen executes the due contract exactly once.
# ---------------------------------------------------------------------------


def test_stopped_room_has_no_background_callbacks_and_reopen_pays_once(room_env):
    env = room_env
    room_a = env.create_room(tag="stop-a")
    room_b = env.create_room(tag="stop-b")
    rec = env.record(name="room-lifecycle-stop-sentinel", room=room_a)

    try:
        for room in (room_a, room_b):
            env.setup_players(room, {"user:jia": 100_000.0, "user:yi": 10_000.0})
        env.set_real_now(EPOCH)
        for room in (room_a, room_b):
            env.set_clock(room, EPOCH)

        # Sentinel in room A: due 1 hour after activation.  The production
        # scheduler must see and evaluate it at 09:00 without paying.
        sentinel = _create_rule_contract(
            env,
            room_a,
            payer="user:jia",
            payee="user:yi",
            amount=1_000.0,
            title="停房哨兵：到期未付合约",
            schedule={
                "type": "interval",
                "interval_seconds": 3_600,
                "max_runs": 1,
                "first_run": "after_interval",
            },
        )
        scanned = _wait_contract_scanned(env, room_a, min_candidates=1)
        assert scanned["failed"] == 0
        assert env.contract(room_a, sentinel)["status"] == "ACTIVE"
        assert env.rule_events(room_a, sentinel) == []
        assert env.cash(room_a, "user:yi") == 10_000.0
        env.wait_for_attestation_tick(room_a, timeout=25)
        rec.step(
            actor="system",
            action="A 房激活 1 小时后到期的哨兵合约，等待生产调度在 09:00 实际扫描",
            via="POST /contracts/* + 生产 ContractRuleScheduler（含认证 tick）",
            channel="service",
            result="candidates>=1, failed=0, 未到期不付款、无 rule 事件",
        )

        # Stop A and move its persisted clock to the due instant (no HTTP to the
        # stopped room: the middleware would auto-activate it).
        engine_a = env.engine(room_a)
        env.stop_room(room_a)
        env.assert_stopped(room_a, engine_a)
        env.set_clock(room_a, _at(3_600))
        assert env.clock_state(room_a)["logical_now_utc"] == (_at(3_600)).isoformat()
        rec.step(
            actor="system",
            action="停止 A 房并把其逻辑时钟（仅 meta 锚点）拨到 10:00 到期时刻",
            via="POST /rooms/{id}/close -> RoomManager.stop_room",
            channel="system",
            result="A inactive；不发送任何会触发自动重开的 HTTP 请求",
        )

        # While A is stopped and due, the other room keeps progressing.
        b_contract = _create_rule_contract(
            env,
            room_b,
            payer="user:jia",
            payee="user:yi",
            amount=500.0,
            title="B 房正常付款（A 停房期间）",
            schedule={"type": "once"},
        )
        env.wait_for_event(room_b, "CONTRACT_RULE_EXECUTED", contract_id=b_contract, timeout=25)
        assert env.cash(room_b, "user:yi") == 10_500.0
        assert env.contract(room_b, b_contract)["status"] == "SETTLED"
        rec.step(
            actor="system",
            action="A 停房期间在 B 房激活一次性付款合约",
            via="POST /contracts/* + 生产调度",
            channel="service",
            result="B 在 1-2 个周期内付款 500；A 未受影响",
        )

        # Negative check: at least two scheduler intervals with A at the due
        # instant and stopped; nothing may change or call back.
        before, after = env.observe_quiet(room_a, seconds=2.6)
        assert before == after, "stopped room changed state during quiet observation"
        assert env.rule_events(room_a, sentinel) == []
        assert env.contract(room_a, sentinel)["status"] == "ACTIVE"
        assert env.cash(room_a, "user:yi") == 10_000.0
        assert env.cash(room_a, "user:jia") == 100_000.0
        assert room_engine_active(room_a) is False
        rec.step(
            actor="observe",
            action="静默观察 2.6s（≥2 个 1s 调度周期）：哨兵到期但房间已停",
            via="room_scenario_support.observe_quiet（仅负向检查）",
            channel="observe",
            result="账本/事件/合约状态完全不变；无后台回调",
        )

        # Reopen A: its clock is already at 10:00, so the sentinel becomes due
        # and the production scheduler must pay exactly once.
        env.start_room(room_a)
        env.assert_production_schedulers_running(room_a)
        env.assert_attestation_wired(room_a)
        env.wait_for_event(room_a, "CONTRACT_RULE_EXECUTED", contract_id=sentinel, timeout=25)
        assert env.contract(room_a, sentinel)["status"] == "SETTLED"
        assert env.cash(room_a, "user:yi") == 11_000.0
        assert len(env.rule_events(room_a, sentinel)) == 1
        rec.step(
            actor="system",
            action="重开 A 房（时钟仍为 10:00）",
            via="POST /rooms/{id}/activate",
            channel="service",
            result="哨兵合约由生产调度自动执行一次并 SETTLED，B 房余额不变",
        )

        # Replay/idempotency: further scheduler cycles and another stop must not
        # execute the settled rule again.
        env.observe_quiet(room_a, seconds=2.4)
        assert len(env.rule_events(room_a, sentinel)) == 1
        assert env.cash(room_a, "user:yi") == 11_000.0
        env.stop_room(room_a)
        env.stop_room_direct(room_a)
        env.start_room(room_a)
        env.wait_for_attestation_tick(room_a, timeout=25)
        assert len(env.rule_events(room_a, sentinel)) == 1
        assert env.cash(room_a, "user:yi") == 11_000.0
        rec.step(
            actor="system",
            action="再等两个调度周期、重复停房/重开后检查重复执行",
            via="RoomManager.stop_room; POST /rooms/{id}/activate",
            channel="system",
            result="哨兵 rule 事件仍为 1，余额不变（不重复付款）",
        )

        env.assert_real_data_untouched()
        docs = rec.save()
        assert Path(docs["markdown"]).exists()
    finally:
        rec.extra(
            "负向检查方法",
            "停房前让生产调度真实扫描到该哨兵合约（candidates>=1, failed=0）；"
            "停房后用仅写 meta 锚点的方式把逻辑时钟拨到到期时刻，"
            "静默 2.6s 后比对 events 全量 id 与各表计数。",
        )


# ---------------------------------------------------------------------------
# 5. Default agency over HTTP is usable; production attestation tick issues the
#    NO_OBJECTION claim at the deadline with zero adapter calls and idempotently.
# ---------------------------------------------------------------------------


def test_default_agency_via_http_and_production_attestation_cycle(room_env):
    env = room_env
    room = env.create_room(tag="attest")
    env.setup_players(room, {"user:client": 100_000.0, "user:mallory": 100_000.0})
    rec = env.record(name="room-lifecycle-attestation-tick", room=room)

    try:
        request = base_request(
            mode="NO_OBJECTION",
            obs_start=T1,
            obs_end=T2,
            subject_id="user:subject",
            object_ref="contract:no-objection-1",
            fee=0.0,
            guarantee_limit=0.0,
            challenge_window_seconds=300,
        )
        created = _create_attestation_case(
            env,
            room,
            actor="user:client",
            request_key="no-objection-case-1",
            request=request,
            accept_key="no-objection-case-1-accept",
        )
        case_id = created["case_id"]
        rec.step(
            actor="user:client",
            action="向默认核验官委托 NO_OBJECTION 核验（观察 10:00-11:00，挑战窗 300s）",
            via="POST /information/attestation/requests（默认 NPC 自动 OFFER）+ /accept",
            channel="player",
            result=f"case_id={case_id}",
        )

        # Before the deadline: production tick at 11:00 must issue nothing.
        env.set_clock(room, T2)
        at_end = _wait_attestation_cycle_at(env, room, T2)
        assert at_end["errors"] == 0
        assert at_end["adapter_calls"] == 0
        assert env.count(room, "attestation_claims") == 0
        case_open = env.request(
            "GET", f"/information/attestation/cases/{case_id}", room=room, actor="user:client"
        ).json()["case"]
        assert case_open["status"] == "OPEN"
        assert case_open["guarantee_reserved"] == 0.0
        rec.step(
            actor="system",
            action="逻辑 11:00（挑战截止 11:05 之前）等待生产认证周期",
            via="生产 AttestationService.tick(now=None)（无手工调用）",
            channel="service",
            result="status=OPEN, claims=0, adapter_calls=0",
        )

        # At 11:05 the same production loop issues DEFAULT_PASS with 0 adapters.
        env.set_clock(room, T2_5)
        claims = env.wait_for_claim_count(room, 1, case_id=case_id, timeout=25)
        at_deadline = _wait_attestation_cycle_at(env, room, T2_5)
        assert at_deadline["errors"] == 0
        assert at_deadline["adapter_calls"] == 0
        claim = claims[0]
        assert claim["conclusion"] == "DEFAULT_PASS"
        assert claim["statement_kind"] == "NO_OBJECTION_PASS"
        assert int(claim["version"]) == 1
        assert env.count(room, "attestation_adapter_calls") == 0
        case_issued = env.request(
            "GET", f"/information/attestation/cases/{case_id}", room=room, actor="user:client"
        ).json()["case"]
        assert case_issued["status"] == "ISSUED"

        # Read views over authenticated HTTP; outsider gets the generic 404.
        claims_view = env.request(
            "GET",
            f"/information/attestation/cases/{case_id}/claims",
            room=room,
            actor="user:client",
        ).json()
        assert [c["claim_id"] for c in claims_view["items"]] == [claim["claim_id"]]
        claim_view = env.request(
            "GET",
            f"/information/attestation/claims/{claim['claim_id']}",
            room=room,
            actor="user:client",
        ).json()
        assert claim_view["claim"]["conclusion"] == "DEFAULT_PASS"
        outsider = env.request(
            "GET",
            f"/information/attestation/cases/{case_id}",
            room=room,
            actor="user:mallory",
            expect=404,
        )
        assert outsider.json()["detail"] == "resource not found or not accessible"
        rec.step(
            actor="system",
            action="逻辑 11:05 生产认证周期自动签发默认通过声明",
            via="生产调度的认证 tick；随后 GET /information/attestation/cases|claims",
            channel="service",
            result="DEFAULT_PASS v1, status=ISSUED, adapter_calls=0；旁观者 404 通用拒绝",
        )

        # Idempotence: another production cycle at the same instant adds nothing.
        fresh = env.wait_for_next_attestation_tick(room, timeout=25)
        assert fresh["errors"] == 0 and fresh["adapter_calls"] == 0
        assert env.count(room, "attestation_claims") == 1
        assert env.count(room, "attestation_adapter_calls") == 0
        assert env.count(room, "attestation_cases") == 1
        rec.step(
            actor="system",
            action="同一时刻再经过至少一个生产认证周期",
            via="生产调度（重复 tick 幂等）",
            channel="service",
            result="claims=1, adapter_calls=0, cases=1",
        )

        env.assert_real_data_untouched()
        docs = rec.save()
        assert Path(docs["markdown"]).exists()
    finally:
        rec.extra(
            "默认机构使用",
            "经 HTTP 委托与接受后由生产调度自动签发；未调用任何 AttestationService 方法。",
        )
