"""Bounded, deterministic, read-only contract choice counterfactuals (设计 14 §4.4).

Core: one explicit ``run_rules`` or manual ``settle`` on the current committed
snapshot of the current ACTIVE contract.  It copies the room SQLite database
once (read-only source, size guard), points *this thread's* room connection at
the temporary snapshot while keeping ``room_id_var``/room clock/meta intact,
runs the real ``ContractService``/rules/ledger/rights once, and delegates all
output rendering to :mod:`.counterfactual_views`.  The formal room database,
clock, messages and quotas are never written; temporary snapshots are removed
in ``finally``.

Public surface: :func:`simulate_contract_rule_choice` (also re-exported by
``ifrontier.services.economic_explain``).
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from ifrontier.infra.sqlite import db as db_module
from ifrontier.infra.sqlite.contracts import get_contract as sqlite_get_contract
from ifrontier.infra.sqlite.db import room_id_var
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.services.contract_authority import ContractDebitAuthorizationError
from ifrontier.services.contracts import ContractService, trusted_system_execution
from ifrontier.services.game_time import economic_now, parse_time_utc, room_clock_state

from .contracts import explain_contract
from .counterfactual_views import (
    DEFAULT_MAX_SNAPSHOT_BYTES,
    EXPLANATION_NAME,
    MAX_SNAPSHOT_ENV,
    _append_unknowns,
    _build_ok_result,
    _counterfactual_markers,
    _formal_block,
    _not_supported_scope,
    _request_block,
    _supported_scope,
    _unknowns_intro,
)
from .sources import (
    SCHEMA_VERSION,
    _contract_authorised,
    _contract_context,
    _denial,
    _iso,
    _load_contract_events,
)

SUPPORTED_ACTIONS = ("run_rules", "settle")

__all__ = [
    "EXPLANATION_NAME",
    "SUPPORTED_ACTIONS",
    "DEFAULT_MAX_SNAPSHOT_BYTES",
    "MAX_SNAPSHOT_ENV",
    "simulate_contract_rule_choice",
]

# ``as_of`` 是“现在”的断言，不是任意时点回放：冻结时钟要求精确匹配，运行中
# 的时钟只接受当前经济时刻附近的一小段漂移，并如实记录实际执行时刻。
_FROZEN_AS_OF_TOLERANCE_SECONDS = 1e-6
_RUNNING_AS_OF_TOLERANCE_SECONDS = 2.0


def _log(level: str, message: str, *args: Any) -> None:
    # 延迟导入日志器，避免 explanations 包被更早导入时引入多余依赖。
    try:
        from ifrontier.core.logger import get_logger

        get_logger(__name__).log(
            {"debug": 10, "info": 20, "warning": 30, "error": 40}.get(level, 20),
            message,
            *args,
        )
    except Exception:
        return

def _norm(value: Any) -> str:
    return str(value or "").strip().lower()

def _max_snapshot_bytes() -> int:
    raw = os.getenv(MAX_SNAPSHOT_ENV)
    if raw:
        try:
            value = int(str(raw).strip())
        except (TypeError, ValueError):
            value = 0
        if value > 0: return value
    return DEFAULT_MAX_SNAPSHOT_BYTES

def _snapshot_size_bytes(path: Path) -> int:
    total = 0
    try:
        if path.exists():
            total += int(path.stat().st_size)
        wal = path.with_name(path.name + "-wal")
        if wal.exists():
            total += int(wal.stat().st_size)
    except OSError:
        return total
    return total

def _env_clock_pinned() -> bool:
    raw = os.getenv("IF_GAME_NOW_UTC")
    if not raw:
        return False
    try:
        parse_time_utc(raw)
    except (TypeError, ValueError):
        return False
    return True

def _actor_is_system(actor: Any) -> bool:
    ident = _norm(actor)
    return ident == "system" or ident.startswith("system:")

def _actor_rejection_code(message: str) -> str:
    text = str(message or "")
    if "scheduled-only" in text:
        return "manual_trigger_not_allowed"
    if "not scheduled for automatic execution" in text:
        return "system_trigger_not_scheduled"
    return "actor_not_authorized"

def _engine_rejection_category(message: str) -> str:
    """Map engine ValueError text to a coarse, non-secret reason category."""

    text = str(message or "").lower()
    if any(
        token in text
        for token in (
            "schedule",
            "interval_seconds",
            "max_runs",
            "first_run",
            "unsupported schedule",
        )
    ):
        return "invalid_rule_schedule"
    if any(token in text for token in ("rule_state", "rules missing", "rules invalid", "rule_id", "invalid rule", "invalid actions")):
        return "invalid_contract_configuration"
    if any(token in text for token in ("contract terms", "transfers missing", "invalid transfer", "transfers must be")):
        return "invalid_contract_configuration"
    if "price not available" in text:
        return "missing_price"
    # Runtime failures that depend on state the observer may not be allowed to
    # read (another contract's status/balance, a credential's availability)
    # share one coarse category so the trial does not become an existence
    # oracle for hidden references. The engine's transaction rolled back.
    return "engine_rejected"

def _not_feasible_envelope(
    *,
    observer: Any,
    action: str,
    rule_id: Optional[str],
    actor_id: Any,
    as_of_requested: Optional[datetime],
    contract_id: str,
    code: str,
    stage: str,
    reason: str,
    formal: Optional[Dict[str, Any]] = None,
    detail: Optional[Dict[str, Any]] = None,
    time_block: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "explanation": EXPLANATION_NAME,
        "audience": "private",
        "observer": "" if observer is None else str(observer),
        "as_of": _iso(as_of_requested) if as_of_requested is not None else None,
        "status": "not_feasible",
        "summary": f"无法进行试算：{reason}。未执行任何动作，未写入正式记录。",
        "request": _request_block(contract_id=contract_id, action=action, rule_id=rule_id, actor_id=actor_id, observer=observer, as_of_requested=as_of_requested),
        "feasibility": {
            "feasible": False,
            "code": code,
            "stage": stage,
            "reason": reason,
            "detail": dict(detail or {}),
            "formal_state_unchanged": True,
        },
        "formal": formal,
        "hypothetical": None,
        "comparison": None,
        "unknowns": _unknowns_intro(),
        "coverage": {
            "scope": "single_action_counterfactual",
            "complete": False,
            "complete_within_declared_scope": False,
            "full_historical_evidence": False,
            "degraded": True,
            "missing": [code],
            "not_simulated": True,
            "supported": _supported_scope(),
            "not_supported": _not_supported_scope(),
            "notes": [
                "不可行/拒绝路径不执行引擎、不改正式状态；没有可供对照的假设执行结果。",
                "仅返回观察者有权读取的正式事实与本次请求的拒绝原因。",
            ],
        },
    }
    if time_block:
        body["coverage"]["time"] = time_block
    if formal and isinstance(formal.get("explanation"), dict):
        _append_unknowns(body["unknowns"], formal["explanation"].get("unknowns") or [])
    body.update(_counterfactual_markers())
    return body

def _denied_envelope(
    *,
    observer: Any,
    action: str,
    rule_id: Optional[str],
    actor_id: Any,
    as_of_requested: Optional[datetime],
) -> Dict[str, Any]:
    body = _denial(EXPLANATION_NAME, observer, as_of=as_of_requested)
    body["summary"] = "无法提供该试算：观察者无权查看，或目标不存在；不披露证据是否存在。"
    # contract_id=None: 不泄露目标身份
    body["request"] = _request_block(contract_id=None, action=action, rule_id=rule_id, actor_id=actor_id, observer=observer, as_of_requested=as_of_requested)
    body["feasibility"] = {
        "feasible": False,
        "code": "denied",
        "stage": "observer_authorization",
        "reason": "观察者无权读取该合约，或目标不存在。",
        "formal_state_unchanged": True,
    }
    body["formal"] = None
    body["hypothetical"] = None
    body["comparison"] = None
    body["coverage"] = {
        "scope": "single_action_counterfactual",
        "complete": False,
        "complete_within_declared_scope": False,
        "full_historical_evidence": False,
        "degraded": True,
        "missing": ["not_available"],
        "not_simulated": True,
        "supported": _supported_scope(),
        "not_supported": _not_supported_scope(),
        "notes": ["拒绝结果与目标是否存在、合同当事人或金额无关，避免存在性侧信道。"],
    }
    body.update(_counterfactual_markers())
    return body

def _minimal_formal(row: Any, contract_id: str) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    return {
        "is_formal_fact": True,
        "is_hypothetical": False,
        "contract_id": contract_id,
        "contract_status": str(getattr(row, "status", "") or ""),
        "source": "current contract row (formal snapshot unavailable for full explanation)",
        "explanation": None,
    }

def _copy_source_snapshot(dest_path: Path, room: str) -> Dict[str, Any]:
    """Copy the committed source DB once into a private temp snapshot.

    Prefers a fresh read-only connection to the room file so only committed
    state is copied (uncommitted caller writes never leak into the trial).
    Falls back to a same-thread backup for non-file/custom test databases.
    """

    limit = _max_snapshot_bytes()
    path = Path(db_module._get_db_path(room))
    if path.exists():
        source_bytes = _snapshot_size_bytes(path)
        if source_bytes > limit:
            return {
                "ok": False,
                "code": "snapshot_too_large",
                "reason_code": "source_database_exceeds_limit",
                "source_bytes": source_bytes,
                "limit_bytes": limit,
            }
        source = None
        dest = None
        try:
            source = sqlite3.connect(
                path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0
            )
            source.execute("PRAGMA busy_timeout=5000")
            dest = sqlite3.connect(str(dest_path), timeout=5.0)
            dest.row_factory = sqlite3.Row
            source.backup(dest)
            dest.execute("PRAGMA foreign_keys = ON")
            return {
                "ok": True,
                "dest": dest,
                "mode": "sqlite_backup_read_only_source",
                "source_bytes": source_bytes,
                "limit_bytes": limit,
            }
        except (sqlite3.Error, OSError) as exc:
            _log("warning", "counterfactual snapshot failed for room %s: %s", room, exc)
            for conn in (source, dest):
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
            return {
                "ok": False,
                "code": "snapshot_unavailable",
                "reason_code": "read_only_backup_failed",
                "limit_bytes": limit,
            }

    # Non-file database (for example an in-memory test connection) or a custom
    # path provider: copy from this thread's live connection. This path is
    # explicitly labelled in the output and never used when the room file exists.
    conns = getattr(db_module._TLS, "conns", None) or {}
    live = conns.get(room)
    if live is None:
        return {
            "ok": False,
            "code": "snapshot_unavailable",
            "reason_code": "source_database_missing",
            "limit_bytes": limit,
        }
    dest = None
    try:
        dest = sqlite3.connect(str(dest_path), timeout=5.0)
        dest.row_factory = sqlite3.Row
        live.backup(dest)
        dest.execute("PRAGMA foreign_keys = ON")
        return {
            "ok": True,
            "dest": dest,
            "mode": "sqlite_backup_live_connection",
            "source_bytes": None,
            "limit_bytes": limit,
        }
    except (sqlite3.Error, OSError) as exc:
        _log("warning", "counterfactual live backup failed for room %s: %s", room, exc)
        if dest is not None:
            try:
                dest.close()
            except Exception:
                pass
        return {
            "ok": False,
            "code": "snapshot_unavailable",
            "reason_code": "live_backup_failed",
            "limit_bytes": limit,
        }

class _IsolationState:
    __slots__ = ("room", "wrapper", "previous", "had_previous", "txn_token")

    def __init__(self, room: str, wrapper: Any, previous: Any, had_previous: bool, txn_token: Any) -> None:
        self.room = room
        self.wrapper = wrapper
        self.previous = previous
        self.had_previous = had_previous
        self.txn_token = txn_token

def _install_isolated_connection(room: str, raw_conn: sqlite3.Connection) -> _IsolationState:
    tls = db_module._TLS
    conns = getattr(tls, "conns", None)
    if conns is None:
        conns = {}
        tls.conns = conns
    had_previous = room in conns
    previous = conns.get(room)
    wrapper = db_module._TransactionAwareConnection(raw_conn)
    conns[room] = wrapper
    # The temp DB has no outer transaction; run the engine's own BEGIN/COMMIT
    # (or savepoints) instead of inheriting the caller's outer transaction flag.
    txn_token = None
    try:
        if db_module._transaction_active.get():
            txn_token = db_module._transaction_active.set(False)
    except Exception:
        txn_token = None
    return _IsolationState(room, wrapper, previous, had_previous, txn_token)

def _restore_isolated_connection(state: _IsolationState) -> None:
    conns = getattr(db_module._TLS, "conns", None)
    if conns is not None:
        if state.had_previous:
            conns[state.room] = state.previous
        else:
            conns.pop(state.room, None)
    if state.txn_token is not None:
        try:
            db_module._transaction_active.reset(state.txn_token)
        except Exception:
            pass

def _check_as_of(
    as_of_dt: Optional[datetime], now_dt: datetime, clock_frozen: bool
) -> Tuple[str, Optional[Dict[str, Any]]]:
    if as_of_dt is None:
        return "current_economic_instant", None
    delta = abs((as_of_dt - now_dt).total_seconds())
    tolerance = (
        _FROZEN_AS_OF_TOLERANCE_SECONDS if clock_frozen else _RUNNING_AS_OF_TOLERANCE_SECONDS
    )
    if delta <= tolerance:
        if clock_frozen:
            return "frozen_room_clock_at_as_of", None
        return (
            "running_room_clock_within_tolerance; simulation executed at the actual current economic instant",
            None,
        )
    return (
        "mismatch",
        {
            "code": "as_of_not_current_economic_instant",
            "stage": "time",
            "reason": "试算只作用于房间当前经济时刻；不能回放任意过去或未来时点",
            "detail": {
                "requested_as_of": _iso(as_of_dt),
                "current_economic_instant": _iso(now_dt),
                "clock_frozen": bool(clock_frozen),
                "tolerance_seconds": tolerance,
                "note": "冻结/暂停时钟可用 as_of 精确对齐；运行中的时钟只接受当前时刻附近并会记录实际执行时刻。",
            },
        },
    )

def simulate_contract_rule_choice(
    contract_id: str,
    *,
    observer: str,
    actor_id: str,
    rule_id: Optional[str] = None,
    action: str = "run_rules",
    as_of: Any = None,
) -> Dict[str, Any]:
    """Simulate one explicit contract choice on an isolated snapshot (read-only).

    Parameters
    ----------
    contract_id:
        Contract to inspect.  The observer must be able to read it under the
        same rule as :func:`explain_contract` (current parties/required
        signers/invited/signed/creator; archived lifecycle identities when the
        row is gone).
    observer:
        Identity whose view and disclosure permissions are used.  Unauthorised
        observers and non-existent targets receive the same generic denial.
    actor_id:
        Identity that would trigger the action.  It must be allowed by the
        contract's *current* trigger policy, exactly as the engine checks it
        (including trusted ``system`` / ``system:tick`` scheduler identities
        for scheduled scopes).  Actor account bankruptcy/spectator status is
        deliberately not re-checked here because the engine's ``run_rules`` /
        ``settle`` paths do not gate them.
    rule_id:
        For ``run_rules`` only: selects the primary outcome / explanation.
        ``run_rules`` itself still executes every due rule, like the engine.
    action:
        ``"run_rules"`` or ``"settle"``.
    as_of:
        Assertion of the current economic instant.  With a paused/pinned clock
        it must match the room's current economic instant; with a running clock
        a small drift is accepted and the actual execution instant is reported.
        Arbitrary past/future replay is out of scope.

    Returns
    -------
    dict
        ``status`` is ``"ok"`` (action simulated), ``"not_feasible"`` (legal
        observer but the action/actor/contract/time cannot be simulated) or
        ``"denied"`` (generic authorization failure).  Only ``"ok"`` contains a
        ``hypothetical`` section; ``formal`` always describes only committed
        facts.  The function never writes to the formal room database.
    """

    # -- argument validation (independent of target existence) -----------------
    action_key = str(action or "").strip().lower()
    if action_key not in SUPPORTED_ACTIONS:
        raise ValueError("unsupported action")
    selected_rule: Optional[str]
    if rule_id is None:
        selected_rule = None
    else:
        selected_rule = str(rule_id).strip()
        if not selected_rule:
            selected_rule = None
    if action_key == "settle" and selected_rule is not None:
        raise ValueError("rule_id only applies to action='run_rules'")
    as_of_dt: Optional[datetime] = None
    if as_of is not None:
        try:
            as_of_dt = parse_time_utc(as_of, name="as_of")
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid as_of") from exc

    cid = str(contract_id or "").strip()
    actor_value = "" if actor_id is None else str(actor_id)

    # -- cheap source-side read/authorization: never snapshot for a stranger ---
    try:
        row0, events0 = _contract_context(cid) if cid else (None, [])
    except Exception:
        row0, events0 = None, []
    if not cid or (row0 is None and not events0) or not _contract_authorised(observer, row0, events0):
        return _denied_envelope(
            observer=observer,
            action=action_key,
            rule_id=selected_rule,
            actor_id=actor_value,
            as_of_requested=as_of_dt,
        )

    room = str(room_id_var.get() or "default")
    temp_dir = Path(tempfile.mkdtemp(prefix="ifrontier-counterfactual-"))
    temp_db = temp_dir / "snapshot.db"
    dest: Optional[sqlite3.Connection] = None
    isolation: Optional[_IsolationState] = None
    try:
        snapshot_meta = _copy_source_snapshot(temp_db, room)
        if not snapshot_meta.get("ok"):
            return _not_feasible_envelope(
                observer=observer,
                action=action_key,
                rule_id=selected_rule,
                actor_id=actor_value,
                as_of_requested=as_of_dt,
                contract_id=cid,
                code=str(snapshot_meta.get("code") or "snapshot_unavailable"),
                stage="snapshot",
                reason=(
                    "当前房间数据库超过试算快照上限，未复制、未模拟"
                    if snapshot_meta.get("code") == "snapshot_too_large"
                    else "无法创建一致、隔离的只读快照，未模拟"
                ),
                formal=_minimal_formal(row0, cid),
                detail={
                    k: v
                    for k, v in snapshot_meta.items()
                    if k
                    in {
                        "reason_code",
                        "source_bytes",
                        "limit_bytes",
                        "max_snapshot_env",
                    }
                }
                | {"max_snapshot_env": MAX_SNAPSHOT_ENV},
            )
        dest = snapshot_meta["dest"]
        isolation = _install_isolated_connection(room, dest)
        return _simulate_in_snapshot(
            cid=cid,
            observer=observer,
            actor_value=actor_value,
            selected_rule=selected_rule,
            action=action_key,
            as_of_dt=as_of_dt,
            snapshot_meta=snapshot_meta,
        )
    finally:
        if isolation is not None:
            _restore_isolated_connection(isolation)
        if dest is not None:
            try:
                dest.close()
            except Exception:
                pass
        try:
            shutil.rmtree(temp_dir, ignore_errors=True)
        except Exception:
            pass

def _simulate_in_snapshot(
    *,
    cid: str,
    observer: Any,
    actor_value: str,
    selected_rule: Optional[str],
    action: str,
    as_of_dt: Optional[datetime],
    snapshot_meta: Dict[str, Any],
) -> Dict[str, Any]:
    # All reads below go to the isolated snapshot connection for this thread.
    clock = room_clock_state()
    now_dt = parse_time_utc(clock.get("logical_now_utc"), name="economic_now")
    clock_paused = bool(clock.get("paused"))
    clock_frozen = bool(clock_paused or _env_clock_pinned())

    row, events = _contract_context(cid)
    if row is None or not _contract_authorised(observer, row, events):
        return _denied_envelope(
            observer=observer,
            action=action,
            rule_id=selected_rule,
            actor_id=actor_value,
            as_of_requested=as_of_dt,
        )

    formal_exp = explain_contract(cid, observer=observer, as_of=now_dt)
    if not isinstance(formal_exp, dict) or formal_exp.get("status") != "ok":
        return _denied_envelope(
            observer=observer,
            action=action,
            rule_id=selected_rule,
            actor_id=actor_value,
            as_of_requested=as_of_dt,
        )

    as_of_basis, as_of_error = _check_as_of(as_of_dt, now_dt, clock_frozen)
    time_block = {
        "snapshot_at": _iso(now_dt),
        "as_of_requested": _iso(as_of_dt) if as_of_dt is not None else None,
        "as_of_basis": as_of_basis,
        "clock_frozen": clock_frozen,
        "clock_paused": clock_paused,
        "time_source": (
            "room clock paused at anchor"
            if clock_paused
            else (
                "room clock pinned by IF_GAME_NOW_UTC"
                if clock_frozen
                else "running room economic clock (real time)"
            )
        ),
    }

    formal_block = _formal_block(cid=cid, row=row, formal_exp=formal_exp, now_dt=now_dt)
    base_common = dict(
        observer=observer,
        action=action,
        rule_id=selected_rule,
        actor_id=actor_value,
        as_of_requested=as_of_dt,
        contract_id=cid,
    )

    # -- time pin -------------------------------------------------------------
    if as_of_error is not None:
        return _not_feasible_envelope(
            **base_common,
            code=as_of_error["code"],
            stage=as_of_error["stage"],
            reason=as_of_error["reason"],
            formal=formal_block,
            detail=as_of_error.get("detail"),
            time_block=time_block,
        )

    # -- only current ACTIVE contracts ---------------------------------------
    if str(row.status or "").upper() != "ACTIVE":
        return _not_feasible_envelope(
            **base_common,
            code="contract_not_active",
            stage="contract_status",
            reason="只对当前 ACTIVE 的合约试算；未激活、已终态或已终止的合约不可试算",
            formal=formal_block,
            detail={"contract_status": str(row.status or "")},
            time_block=time_block,
        )

    # -- actor authorization, exactly as the engine checks trigger policy -----
    svc = ContractService(SqliteEventStore())
    actor_is_system = _actor_is_system(actor_value)
    try:
        if actor_is_system:
            with trusted_system_execution():
                svc._assert_trigger_authorized(row, actor_id=actor_value, action=action)
        else:
            svc._assert_trigger_authorized(row, actor_id=actor_value, action=action)
    except ValueError as exc:
        code = _actor_rejection_code(str(exc))
        return _not_feasible_envelope(
            **base_common,
            code=code,
            stage="actor_authorization",
            reason="该身份在当前触发策略下不能执行此动作；未求值条件、未试算",
            formal=formal_block,
            detail={
                "actor_kind": "system" if actor_is_system else "manual",
                "contract_location": "formal.explanation.control / terms.trigger_policy",
            },
            time_block=time_block,
        )

    # -- action applicability / argument selectors ----------------------------
    try:
        terms = json.loads(row.terms_json) if row.terms_json else {}
    except (TypeError, json.JSONDecodeError):
        terms = None
    if not isinstance(terms, dict):
        return _not_feasible_envelope(
            **base_common,
            code="terms_unreadable",
            stage="terms",
            reason="当前条款无法解析，不能试算",
            formal=formal_block,
            time_block=time_block,
        )

    dict_rules: List[Dict[str, Any]] = []
    if action == "run_rules":
        raw_rules = terms.get("rules")
        if not isinstance(raw_rules, list):
            return _not_feasible_envelope(
                **base_common,
                code="no_rules",
                stage="action_applicability",
                reason="该合约没有可执行规则；未执行 run_rules",
                formal=formal_block,
                time_block=time_block,
            )
        dict_rules = [rule for rule in raw_rules if isinstance(rule, dict)]
        if not dict_rules:
            return _not_feasible_envelope(
                **base_common,
                code="no_rules",
                stage="action_applicability",
                reason="该合约没有可执行规则；未执行 run_rules",
                formal=formal_block,
                time_block=time_block,
            )
        if selected_rule is not None and not any(
            str(rule.get("rule_id") or "") == selected_rule for rule in dict_rules
        ):
            return _not_feasible_envelope(
                **base_common,
                code="rule_not_found",
                stage="action_applicability",
                reason="所选规则不在当前条款中；未执行 run_rules",
                formal=formal_block,
                detail={"rule_id": selected_rule},
                time_block=time_block,
            )
    else:
        raw_transfers = terms.get("transfers")
        if not isinstance(raw_transfers, list) or not raw_transfers:
            return _not_feasible_envelope(
                **base_common,
                code="contract_transfers_missing",
                stage="action_applicability",
                reason="该合约没有顶层 transfers，不能执行手动 settle；请改用 run_rules 或检查条款",
                formal=formal_block,
                time_block=time_block,
            )

    # -- run the real engine once against the isolated snapshot ---------------
    before_row = row
    before_events = _load_contract_events(cid)
    before_event_ids = {str(event.get("event_id")) for event in before_events}
    after_now_dt = now_dt
    engine_error: Optional[Dict[str, Any]] = None
    try:
        if action == "run_rules":
            if actor_is_system:
                with trusted_system_execution():
                    svc.run_rules(contract_id=cid, actor_id=actor_value)
            else:
                svc.run_rules(contract_id=cid, actor_id=actor_value)
        else:
            if actor_is_system:
                with trusted_system_execution():
                    svc.settle_contract(contract_id=cid, actor_id=actor_value)
            else:
                svc.settle_contract(contract_id=cid, actor_id=actor_value)
    except ContractDebitAuthorizationError as exc:  # authorization, never a default
        _log("info", "counterfactual debit authorization rejected for %s: %s", cid, exc)
        engine_error = {
            "code": "debit_not_authorized",
            "stage": "debit_authorization",
            "reason": "存在未获有效签署授权的付款腿；引擎在任何账本/事件/状态写入前拒绝，且不视为经济违约",
            "detail": {"exception_type": type(exc).__name__},
        }
    except ValueError as exc:
        category = _engine_rejection_category(str(exc))
        _log("info", "counterfactual engine rejected for %s (%s): %s", cid, category, exc)
        engine_error = {
            "code": "simulation_rejected",
            "stage": "engine_rejected",
            "reason": "引擎在隔离试算中拒绝了该动作（配置/引用/运行时不满足）；未产生任何试算分录或正式效果",
            "detail": {"reason_category": category, "exception_type": type(exc).__name__},
        }
    except Exception as exc:  # sqlite/engine failure: fail closed, never leak details
        _log("error", "counterfactual simulation failed for %s: %r", cid, exc)
        engine_error = {
            "code": "simulation_failed",
            "stage": "engine",
            "reason": "隔离试算执行失败；未产生任何试算分录或正式效果",
            "detail": {"exception_type": type(exc).__name__},
        }

    if engine_error is not None:
        # The engine's transaction rolled back on failure; the snapshot has no
        # new receipts. We still report the formal facts and the refusal reason.
        return _not_feasible_envelope(
            **base_common,
            code=engine_error["code"],
            stage=engine_error["stage"],
            reason=engine_error["reason"],
            formal=formal_block,
            detail=engine_error.get("detail"),
            time_block=time_block,
        )

    after_now_dt = economic_now()
    after_row = sqlite_get_contract(cid)
    if after_row is None:
        return _not_feasible_envelope(
            **base_common,
            code="simulation_failed",
            stage="post_simulation",
            reason="试算后无法读取隔离快照中的合约；未产生正式效果",
            formal=formal_block,
            time_block=time_block,
        )
    after_events = _load_contract_events(cid)
    new_events = [
        event for event in after_events if str(event.get("event_id")) not in before_event_ids
    ]
    new_events.sort(key=lambda event: int(event.get("commit_order") or 0))


    return _build_ok_result(
        cid=cid,
        observer=observer,
        actor_value=actor_value,
        actor_is_system=actor_is_system,
        selected_rule=selected_rule,
        action=action,
        as_of_dt=as_of_dt,
        now_dt=now_dt,
        after_now_dt=after_now_dt,
        time_block=time_block,
        snapshot_meta=snapshot_meta,
        formal_block=formal_block,
        formal_exp=formal_exp,
        before_row=before_row,
        after_row=after_row,
        new_events=new_events,
        dict_rules=dict_rules,
        conn=db_module.get_connection(),
    )
