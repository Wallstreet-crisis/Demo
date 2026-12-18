from __future__ import annotations

import hashlib
import json
from contextvars import ContextVar
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List
from uuid import uuid4

from ifrontier.domain.contracts.models import ContractStatus, ParticipationMode
from ifrontier.domain.events.envelope import EventActor, EventEnvelope, EventEnvelopeJson
from ifrontier.domain.events.payloads import (
    ContractActivatedPayload,
    ContractJoinedPayload,
    ContractCreatedPayload,
    ContractProposalApprovedPayload,
    ContractProposalCreatedPayload,
    ContractDefaultedPayload,
    ContractSettledPayload,
    ContractSignedPayload,
    ContractRuleExecutedPayload,
    ContractInvitedPayload,
    ContractTerminatedPayload
)
from ifrontier.domain.events.types import EventType
from ifrontier.infra.sqlite.contracts import (
    ContractRecord,
    create_contract as sqlite_create_contract,
    get_contract as sqlite_get_contract,
    list_contracts_for_player as sqlite_list_contracts_for_player,
    update_contract_status as sqlite_update_contract_status,
    set_contract_has_rules as sqlite_set_contract_has_rules,
    save_contract_rule_state as sqlite_save_contract_rule_state,
    save_contract_terms as sqlite_save_contract_terms,
    join_contract as sqlite_join_contract,
    sign_contract as sqlite_sign_contract,
    create_proposal as sqlite_create_proposal,
    get_proposal as sqlite_get_proposal,
    add_proposal_approval as sqlite_add_proposal_approval,
)
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite import rights as rights_db
from ifrontier.infra.sqlite.ledger import ContractTransfer, apply_contract_transfers, get_snapshot
from ifrontier.infra.sqlite.db import get_connection, is_transaction_active, savepoint, transaction
from ifrontier.core.logger import get_logger
from ifrontier.services.victory import VictoryService
from ifrontier.services.contract_authority import assert_terms_debits_authorized
from ifrontier.services.contract_rules import eval_condition, parse_transfers, should_run
from ifrontier.services.game_time import economic_now, parse_time_utc


_log = get_logger(__name__)

# system:* 身份只能由进程内的受信任调用方（如 RuleScheduler）授予。
# HTTP 请求体里的 actor_id 字符串不能自行获得系统身份。
_trusted_system_execution: ContextVar[bool] = ContextVar(
    "trusted_system_contract_execution", default=False
)


@contextmanager
def trusted_system_execution() -> Iterator[None]:
    token = _trusted_system_execution.set(True)
    try:
        yield
    finally:
        _trusted_system_execution.reset(token)


class ContractService:
    _VALID_TRIGGER_SCOPES = {"ANY_PARTY", "ANY_SIGNER", "CREATOR_ONLY", "SYSTEM_ONLY"}
    _VALID_TRIGGER_EXECUTION_MODES = {"MANUAL", "SCHEDULED", "MANUAL_OR_SCHEDULED"}
    _TRIGGER_ACTIONS = ("activate", "settle", "run_rules")
    _SYSTEM_ACTORS = {"system", "system:tick"}

    def __init__(self, event_store: SqliteEventStore) -> None:
        self._event_store = event_store
        self._victory_service = VictoryService()

    def _get_victory_service(self) -> VictoryService:
        victory_service = getattr(self, "_victory_service", None)
        if victory_service is None:
            victory_service = VictoryService()
            self._victory_service = victory_service
        return victory_service

    @staticmethod
    def _normalize_account_id(value: str) -> str:
        return str(value or "").strip().lower()

    def _refresh_settlement_for_accounts(self, account_ids: List[str]) -> None:
        """合同资产变动后，立即刷新相关账户的状态与总估值。

        这里不主动广播事件，避免资产高频波动导致消息风暴；广播仍由
        VictoryScheduler 在检测到状态变化时统一处理。
        """
        seen = set()
        for acc_id in account_ids:
            nid = self._normalize_account_id(acc_id)
            if not nid or nid in seen:
                continue
            seen.add(nid)
            if self._is_system_actor(nid):
                continue
            try:
                self._get_victory_service().update_player_settlement(nid)
            except Exception as exc:
                # 合同已成功落账，不因单个结算刷新失败阻断主流程；
                # 但必须记录下来，避免状态刷新问题被静默吞掉而难以排查。
                _log.exception("Failed to refresh settlement for account %s after contract mutation: %s", nid, exc)

    @classmethod
    def _default_trigger_policy(cls, *, kind: str, has_rules: bool) -> Dict[str, Dict[str, str]]:
        kind_u = str(kind or "").upper()
        return {
            "activate": {"actor_scope": "CREATOR_ONLY" if kind_u == "CALL" else "ANY_PARTY"},
            "settle": {"actor_scope": "ANY_PARTY"},
            "run_rules": {
                "actor_scope": "ANY_PARTY",
                "execution_mode": "MANUAL_OR_SCHEDULED" if has_rules else "MANUAL",
            },
        }

    @classmethod
    def _normalize_trigger_policy(
        cls,
        *,
        kind: str,
        has_rules: bool,
        trigger_policy: Any | None,
    ) -> Dict[str, Dict[str, str]]:
        policy = cls._default_trigger_policy(kind=kind, has_rules=has_rules)
        if trigger_policy is None:
            return policy

        if isinstance(trigger_policy, str):
            scope = str(trigger_policy or "").upper()
            if scope in cls._VALID_TRIGGER_SCOPES:
                for action in cls._TRIGGER_ACTIONS:
                    policy[action]["actor_scope"] = scope
                if scope == "SYSTEM_ONLY":
                    policy["run_rules"]["execution_mode"] = "SCHEDULED"
                elif scope:
                    policy["run_rules"]["execution_mode"] = "MANUAL"
            return policy

        if not isinstance(trigger_policy, dict):
            return policy

        for action in cls._TRIGGER_ACTIONS:
            raw_action = trigger_policy.get(action)
            if isinstance(raw_action, str):
                scope = str(raw_action or "").upper()
                if scope in cls._VALID_TRIGGER_SCOPES:
                    policy[action]["actor_scope"] = scope
            elif isinstance(raw_action, dict):
                scope = str(raw_action.get("actor_scope") or raw_action.get("scope") or "").upper()
                if action == "run_rules":
                    mode = str(raw_action.get("execution_mode") or raw_action.get("mode") or "").upper()
                    if mode in cls._VALID_TRIGGER_EXECUTION_MODES:
                        policy[action]["execution_mode"] = mode
                    elif scope == "SYSTEM_ONLY":
                        policy[action]["execution_mode"] = "SCHEDULED"
                    elif scope:
                        policy[action]["execution_mode"] = "MANUAL"
                if scope in cls._VALID_TRIGGER_SCOPES:
                    policy[action]["actor_scope"] = scope

        return policy

    @classmethod
    def _normalize_trigger_policy_from_record(cls, contract: ContractRecord) -> Dict[str, Dict[str, str]]:
        raw = contract.trigger_policy
        if raw:
            return cls._normalize_trigger_policy(kind=contract.kind, has_rules=contract.has_rules, trigger_policy=raw)
        return cls._default_trigger_policy(kind=contract.kind, has_rules=contract.has_rules)

    def _actor_matches_scope(self, *, actor_id: str, contract: ContractRecord, scope: str) -> bool:
        actor_norm = self._normalize_account_id(actor_id)
        creator_norm = self._normalize_account_id(contract.creator_id or "")

        if scope == "SYSTEM_ONLY":
            return self._is_system_actor(actor_id)

        if scope == "CREATOR_ONLY":
            return bool(actor_norm) and bool(creator_norm) and actor_norm == creator_norm

        if scope == "ANY_SIGNER":
            signed = {self._normalize_account_id(x) for x in (contract.signed_parties or [])}
            required = {self._normalize_account_id(x) for x in (contract.required_signers or [])}
            return bool(actor_norm) and (actor_norm in signed or actor_norm in required or actor_norm == creator_norm)

        # ANY_PARTY
        parties = {self._normalize_account_id(x) for x in (contract.parties or [])}
        invited = {self._normalize_account_id(x) for x in (contract.invited_parties or [])}
        required = {self._normalize_account_id(x) for x in (contract.required_signers or [])}
        return bool(actor_norm) and (actor_norm in parties or actor_norm in invited or actor_norm in required or actor_norm == creator_norm)

    def _is_system_actor(self, actor_id: str) -> bool:
        if not _trusted_system_execution.get():
            return False
        actor_norm = self._normalize_account_id(actor_id)
        return actor_norm in self._SYSTEM_ACTORS or actor_norm.startswith("system:")

    @classmethod
    def _restricted_account_status(cls, actor_id: str) -> str | None:
        """Resolve the real account behind an actor reference and report a read-only status.

        Short ids (``alice``), prefixed ids (``user:alice``), upper case and
        surrounding whitespace all map to the same account.  Missing accounts
        are not restricted here so legacy tests/callers that only use actor
        strings keep working; the HTTP and facade layers already reject
        unknown requesters when they need an account.
        """
        ident = cls._normalize_account_id(actor_id)
        if not ident:
            return None
        candidates = [ident]
        if ident.startswith("user:"):
            candidates.append(ident[len("user:") :])
        else:
            candidates.insert(0, f"user:{ident}")
        for candidate in candidates:
            if not candidate:
                continue
            try:
                snap = get_snapshot(candidate)
            except ValueError:
                continue
            status = str(getattr(snap, "status", "ACTIVE") or "ACTIVE").upper()
            return status if status in {"BANKRUPT", "SPECTATOR"} else None
        return None

    def _assert_actor_may_initiate(self, actor_id: str, *, action: str) -> None:
        status = self._restricted_account_status(actor_id)
        if status:
            raise ValueError(
                f"PLAYER_{status}: read-only account cannot {action}; existing obligations still settle"
            )

    def _assert_trigger_authorized(self, contract: ContractRecord, *, actor_id: str, action: str) -> None:
        policy = self._normalize_trigger_policy_from_record(contract)
        action_key = str(action or "").strip().lower()
        if action_key not in self._TRIGGER_ACTIONS:
            raise ValueError("unsupported trigger action")

        action_policy = policy.get(action_key, {}) if isinstance(policy, dict) else {}
        scope = str(action_policy.get("actor_scope") or "ANY_PARTY").upper()
        if scope not in self._VALID_TRIGGER_SCOPES:
            scope = "ANY_PARTY"

        if action_key == "run_rules":
            execution_mode = str(action_policy.get("execution_mode") or "MANUAL_OR_SCHEDULED").upper()
            if execution_mode not in self._VALID_TRIGGER_EXECUTION_MODES:
                execution_mode = "MANUAL_OR_SCHEDULED"

            if self._is_system_actor(actor_id):
                if execution_mode in {"SCHEDULED", "MANUAL_OR_SCHEDULED"}:
                    return
                raise ValueError("this contract is not scheduled for automatic execution")

            if execution_mode == "SCHEDULED":
                raise ValueError("this contract is scheduled-only")

        if not self._actor_matches_scope(actor_id=actor_id, contract=contract, scope=scope):
            if scope == "SYSTEM_ONLY":
                raise ValueError("this action is reserved for the scheduler")
            if scope == "CREATOR_ONLY":
                raise ValueError("only contract creator can trigger this action")
            if scope == "ANY_SIGNER":
                raise ValueError("only a required signer can trigger this action")
            raise ValueError("you are not allowed to trigger this action")

    def _assert_contract_debit_authorized(
        self,
        contract: ContractRecord,
        *,
        terms: Any | None = None,
    ) -> None:
        """Require a signed controller for every outgoing economic leg.

        Covers top-level settlement transfers and every rule's
        ``actions.transfers``.  Only the contract's recorded ``signed_parties``
        can authorize a debit (creator/trigger/invited/required status alone
        is insufficient).  A missing authorization is a hard ValueError and
        must be raised before any ledger, right, event or status mutation; it
        is never treated as an economic default.
        """
        if terms is None:
            raw = contract.terms_json
            if not raw:
                return
            try:
                terms = json.loads(raw)
            except (TypeError, json.JSONDecodeError):
                # Malformed terms cannot execute any leg; the existing
                # settle/run validation reports them.  Do not turn an old
                # malformed contract into an authorization/default change.
                return
        if not isinstance(terms, dict):
            return
        assert_terms_debits_authorized(terms, contract.signed_parties)

    @classmethod
    def _validate_attestation_terms(cls, terms: Any, *, contract_id: str) -> Any:
        """Validate restricted attestation references in contract terms.

        The P3 prototype allows a rule condition to compare a declared,
        digest-matched attestation result with a status string.  This check is
        called before activation and before any rule executes; it rejects
        malformed/duplicate bindings, unbound references, arithmetic/amount use
        and over-budget conditions with a ``ValueError`` (no side effects).
        Legacy terms without bindings or ``attestation:`` references return an
        empty spec without importing or reading anything from attestation
        modules.  Bindings are covered by the existing terms digest, so no new
        event type or event field is introduced.
        """

        from ifrontier.services import attestation_contract_refs as attestation_refs

        return attestation_refs.validate_contract_terms(
            terms,
            contract_id=contract_id,
            normalize_condition=lambda expr: cls._normalize_condition_expr(
                expr, contract_id=contract_id
            ),
        )

    @staticmethod
    def _normalize_var_in_expr(v: Any, *, contract_id: str) -> Any:
        if not isinstance(v, str):
            return v
        vv = str(v)
        if vv == "contract.status" or (vv.startswith("contract.status") and ":" not in vv):
            return f"contract.status:{contract_id}"
        if vv.startswith("contract.runs:"):
            parts = vv.split(":")
            if len(parts) == 2 and parts[1]:
                return f"contract.runs:{contract_id}:{parts[1]}"
        return vv

    @classmethod
    def _normalize_condition_expr(cls, expr: Any, *, contract_id: str) -> Any:
        if isinstance(expr, list):
            return [cls._normalize_condition_expr(x, contract_id=contract_id) for x in expr]

        if not isinstance(expr, dict):
            return expr

        if "var" in expr:
            out = dict(expr)
            out["var"] = cls._normalize_var_in_expr(out.get("var"), contract_id=contract_id)
            return out

        if "op" in expr:
            op = str(expr.get("op") or "")
            if op in {"and", "or"}:
                args = cls._normalize_condition_expr(expr.get("args"), contract_id=contract_id)
                return {"op": op, "args": args}
            if op == "not":
                arg = cls._normalize_condition_expr(expr.get("arg"), contract_id=contract_id)
                return {"op": "not", "arg": arg}
            if op in {"==", "!=", ">", ">=", "<", "<="}:
                left = cls._normalize_condition_expr(expr.get("left"), contract_id=contract_id)
                right = cls._normalize_condition_expr(expr.get("right"), contract_id=contract_id)
                if op in {"==", "!="}:
                    if isinstance(left, dict) and str(left.get("var") or "").startswith("contract.status:") and right == "SIGNED":
                        right = "ACTIVE"
                    if isinstance(right, dict) and str(right.get("var") or "").startswith("contract.status:") and left == "SIGNED":
                        left = "ACTIVE"
                return {"op": op, "left": left, "right": right}
            return dict(expr)

        if len(expr) == 1:
            k = next(iter(expr.keys()))
            v = expr.get(k)
            if k in {"and", "or"} and isinstance(v, list):
                return {"op": k, "args": [cls._normalize_condition_expr(x, contract_id=contract_id) for x in v]}
            if k == "not":
                return {"op": "not", "arg": cls._normalize_condition_expr(v, contract_id=contract_id)}
            if k in {"==", "!=", ">", ">=", "<", "<="} and isinstance(v, list) and len(v) == 2:
                left = cls._normalize_condition_expr(v[0], contract_id=contract_id)
                right = cls._normalize_condition_expr(v[1], contract_id=contract_id)
                if k in {"==", "!="}:
                    if isinstance(left, dict) and str(left.get("var") or "").startswith("contract.status:") and right == "SIGNED":
                        right = "ACTIVE"
                    if isinstance(right, dict) and str(right.get("var") or "").startswith("contract.status:") and left == "SIGNED":
                        left = "ACTIVE"
                return {"op": k, "left": left, "right": right}

        return {kk: cls._normalize_condition_expr(vv, contract_id=contract_id) for kk, vv in expr.items()}

    @staticmethod
    def _apply_default_partial_fill(
        *,
        transfers: List[ContractTransfer],
        default_policy: Dict[str, Any] | None,
        now: Any = None,
        diagnostics: Dict[str, Any] | None = None,
    ) -> tuple[List[ContractTransfer], float, Dict[str, Any]]:
        if not transfers:
            raise ValueError("transfers must be non-empty")

        dp = default_policy if isinstance(default_policy, dict) else {}
        params = dp.get("params") if isinstance(dp.get("params"), dict) else {}
        min_fill_ratio = float(params.get("min_fill_ratio") or 0.0)

        required_by_key: Dict[tuple[str, str, str], float] = {}
        required_by_from: Dict[str, Dict[str, float]] = {}
        for t in transfers:
            key = (t.from_account_id, t.asset_type, t.symbol)
            required_by_key[key] = float(required_by_key.get(key) or 0.0) + float(t.quantity)
            from_map = required_by_from.get(t.from_account_id)
            if from_map is None:
                from_map = {}
                required_by_from[t.from_account_id] = from_map
            k2 = f"{t.asset_type}:{t.symbol}"
            from_map[k2] = float(from_map.get(k2) or 0.0) + float(t.quantity)

        ratios: List[float] = []
        now_dt = parse_time_utc(now, name="now") if now is not None else economic_now()
        for (from_id, asset_type, symbol), req in required_by_key.items():
            if req <= 0:
                continue
            reason = "ok"
            detail: Dict[str, Any] = {}
            if asset_type == "CASH":
                snap = get_snapshot(from_id)
                avail = float(snap.cash)
                if avail + 1e-9 < req:
                    reason = "insufficient_cash"
            elif asset_type == "EQUITY":
                snap = get_snapshot(from_id)
                avail = float(snap.positions.get(symbol, 0.0))
                if avail + 1e-9 < req:
                    reason = "insufficient_position"
            elif asset_type == "RIGHT":
                right = rights_db.get_right_row(symbol)
                avail = 0.0
                if right is not None and str(right["holder_id"]) == str(from_id):
                    status = str(right["status"])
                    expired = False
                    if right.get("expires_at"):
                        try:
                            expired = parse_time_utc(right["expires_at"]) <= now_dt
                        except ValueError:
                            expired = True
                    # A locked right is unavailable to contract transfers: the
                    # lock must be released/consumed by its own authority first.
                    if status == "ACTIVE" and not expired:
                        avail = 1.0
                    elif status != "ACTIVE":
                        reason = f"right_{status.lower()}"
                    elif expired:
                        reason = "right_expired"
                elif right is None:
                    reason = "right_not_found"
                else:
                    reason = "right_not_held"
            else:
                avail = 0.0
                reason = "unsupported_asset"
            ratios.append(avail / float(req))
            if diagnostics is not None:
                diagnostics.setdefault("availability", []).append(
                    {
                        "from": from_id,
                        "asset_type": asset_type,
                        "symbol": symbol,
                        "required": float(req),
                        "available": float(avail),
                        "ratio": float(avail / float(req)),
                        "reason": reason,
                    }
                )

        if not ratios:
            global_ratio = 1.0
        else:
            global_ratio = min(1.0, float(min(ratios)))
        raw_global_ratio = global_ratio

        if global_ratio < min_fill_ratio:
            global_ratio = 0.0
        # A right is indivisible: a mixed cash+right exchange executes only when
        # both sides are fully available, otherwise it defaults atomically.
        if any(t.asset_type == "RIGHT" for t in transfers) and global_ratio < 1.0 - 1e-9:
            global_ratio = 0.0

        scaled: List[ContractTransfer] = []
        for t in transfers:
            q = float(t.quantity) * float(global_ratio)
            if q <= 1e-9:
                continue
            scaled.append(
                ContractTransfer(
                    from_account_id=t.from_account_id,
                    to_account_id=t.to_account_id,
                    asset_type=t.asset_type,
                    symbol=t.symbol,
                    quantity=float(q),
                )
            )

        shortfall_by_from: Dict[str, Any] = {}
        for from_id, items in required_by_from.items():
            for k2, req in items.items():
                exec_q = float(req) * float(global_ratio)
                short = float(req) - float(exec_q)
                if short <= 1e-9:
                    continue
                m = shortfall_by_from.get(from_id)
                if m is None:
                    m = {}
                    shortfall_by_from[from_id] = m
                m[k2] = float(short)

        if diagnostics is not None:
            diagnostics.update(
                {
                    "min_fill_ratio": float(min_fill_ratio),
                    "raw_global_ratio": float(raw_global_ratio),
                    "global_ratio": float(global_ratio),
                    "fill_ratio": float(global_ratio),
                    "right_indivisible": bool(
                        any(t.asset_type == "RIGHT" for t in transfers)
                    ),
                    "shortfall_by_from": shortfall_by_from,
                    "scaled_legs": [
                        {
                            "from": t.from_account_id,
                            "to": t.to_account_id,
                            "asset_type": t.asset_type,
                            "symbol": t.symbol,
                            "quantity": float(t.quantity),
                        }
                        for t in scaled
                    ],
                }
            )
        return scaled, float(global_ratio), shortfall_by_from

    @staticmethod
    def _terms_digest(terms: Any) -> str | None:
        """Stable SHA-256 (hex) of the canonical execution-time terms.

        Only the digest is recorded on execution events; the full terms body is
        never copied into each event.  Canonicalisation matches
        ``explanations.sources._canonical`` so the explanation service can
        recompute the digest of a clause snapshot and compare it.
        """

        if not isinstance(terms, dict):
            return None
        try:
            canonical = json.dumps(
                terms, sort_keys=True, ensure_ascii=False, separators=(",", ":")
            )
        except (TypeError, ValueError):
            return None
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def _terms_rules_count(terms: Any) -> int:
        if not isinstance(terms, dict):
            return 0
        rules = terms.get("rules")
        if not isinstance(rules, list):
            return 0
        return sum(1 for rule in rules if isinstance(rule, dict))

    @classmethod
    def _terms_evidence_fields(cls, terms: Any) -> Dict[str, Any]:
        return {
            "terms_digest": cls._terms_digest(terms),
            "terms_rules_count": cls._terms_rules_count(terms),
        }

    @classmethod
    def _plan_transfers(
        cls,
        raw_transfers: Any,
        *,
        default_policy: Dict[str, Any] | None,
        now: Any,
    ) -> tuple[List[ContractTransfer], float, Dict[str, Any], Dict[str, Any]]:
        """Parse + scale one transfer list and record execution evidence.

        Shared by manual ``settle_contract`` and ``run_rules`` so both entry
        points produce the same ``transfer_evidence`` (quantity_reads,
        availability, shortfall, scaled_legs, fill ratios) for the same clause
        structure.  It never applies transfers; callers commit the ledger and
        events inside their own transaction.
        """

        quantity_traces: List[Dict[str, Any]] = []
        transfers = parse_transfers(raw_transfers, traces=quantity_traces)
        fill_diagnostics: Dict[str, Any] = {}
        scaled, fill_ratio, shortfall_by_from = cls._apply_default_partial_fill(
            transfers=transfers,
            default_policy=default_policy if isinstance(default_policy, dict) else None,
            now=now,
            diagnostics=fill_diagnostics,
        )
        evidence: Dict[str, Any] = {"quantity_reads": quantity_traces, **fill_diagnostics}
        return scaled, fill_ratio, shortfall_by_from, evidence

    @staticmethod
    def _all_rules_exhausted(rules_raw: Any, rule_state: Dict[str, Any]) -> bool:
        """Mirror the end-of-run exhaustion check used to mark SETTLED."""

        if not isinstance(rules_raw, list):
            return False
        for rule in rules_raw:
            if not isinstance(rule, dict):
                continue
            rule_id = str(rule.get("rule_id") or "")
            if not rule_id:
                return False
            schedule = rule.get("schedule") or {"type": "once"}
            if not isinstance(schedule, dict):
                return False
            st = rule_state.get(rule_id) or {}
            if not isinstance(st, dict):
                return False
            stype = str(schedule.get("type") or "once")
            runs_now = int(st.get("runs") or 0)
            if stype == "once":
                if runs_now < 1:
                    return False
            elif stype == "interval":
                max_runs = schedule.get("max_runs")
                if max_runs is None:
                    return False
                if runs_now < int(max_runs):
                    return False
            else:
                return False
        return True

    def __init__(self, event_store: SqliteEventStore) -> None:
        self._event_store = event_store

    def list_contracts(self, *, player_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        """列出与特定玩家相关的合约：参与的、受邀的、作为签署者的。"""
        pid = str(player_id).lower()
        records = sqlite_list_contracts_for_player(pid, limit=int(limit))

        out = []
        for r in records:
            d = {
                "contract_id": r.contract_id,
                "kind": r.kind,
                "title": r.title,
                "terms_json": r.terms_json,
                "status": r.status,
                "parties": r.parties,
                "required_signers": r.required_signers,
                "signatures": r.signed_parties,  # 正确返回已签署者
                "participation_mode": r.participation_mode or "ALL_SIGNERS",
                "invited_parties": r.invited_parties,
                "created_at": r.created_at,
                "updated_at": r.updated_at,
            }
            try:
                d["terms"] = json.loads(d.get("terms_json") or "{}")
            except Exception:
                d["terms"] = {}
            out.append(d)
        return out

    def create_contract(
        self,
        *,
        kind: str,
        title: str,
        terms: Dict[str, Any],
        parties: List[str],
        required_signers: List[str],
        participation_mode: str | None = None,
        invited_parties: List[str] | None = None,
        trigger_policy: Any | None = None,
        actor_id: str,
        contract_id: str | None = None,
    ) -> str:
        now = economic_now()
        contract_id = str(contract_id).strip() if contract_id else str(uuid4())
        if not contract_id:
            raise ValueError("contract_id is required")

        rules_raw = terms.get("rules") if isinstance(terms, dict) else None
        has_rules = isinstance(rules_raw, list) and any(isinstance(x, dict) for x in rules_raw)

        mode = (participation_mode or ParticipationMode.ALL_SIGNERS.value).upper()
        normalized_trigger_policy = self._normalize_trigger_policy(
            kind=kind,
            has_rules=has_rules,
            trigger_policy=trigger_policy,
        )

        # ID 归一化
        parties = [str(p).lower() for p in (parties or [])]
        required_signers = [str(s).lower() for s in (required_signers or [])]
        invited = [str(i).lower() for i in (invited_parties or [])]
        aid = str(actor_id).lower()
        self._assert_actor_may_initiate(actor_id, action="create a contract")

        sqlite_create_contract(
            contract_id=contract_id,
            kind=kind,
            title=title,
            terms=terms,
            parties=parties,
            required_signers=required_signers,
            invited_parties=invited,
            creator_id=aid,  # 正确记录创建者
            participation_mode=mode,
            has_rules=has_rules,
            trigger_policy=normalized_trigger_policy,
            now=now,
        )

        payload = ContractCreatedPayload(
            contract_id=contract_id,
            kind=kind,
            title=title,
            terms=terms,
            parties=parties,
            required_signers=required_signers,
            created_at=now,
        )
        env = EventEnvelope[ContractCreatedPayload](
            event_type=EventType.CONTRACT_CREATED,
            occurred_at=now,
            correlation_id=uuid4(),
            actor=EventActor(user_id=actor_id),
            payload=payload,
        )
        self._event_store.append(EventEnvelopeJson.from_envelope(env))
        return contract_id

    def create_contracts_batch(
        self,
        *,
        actor_id: str,
        contracts: List[Dict[str, Any]],
    ) -> List[str]:
        now = economic_now()
        self._assert_actor_may_initiate(actor_id, action="create a contract")

        specs: List[Dict[str, Any]] = []
        for c in contracts:
            contract_id = str(uuid4())
            kind = str(c["kind"])
            title = str(c["title"])
            terms = dict(c.get("terms") or {})
            parties = [str(p).lower() for p in list(c.get("parties") or [])]
            required_signers = [str(s).lower() for s in list(c.get("required_signers") or [])]
            participation_mode = (c.get("participation_mode") or ParticipationMode.ALL_SIGNERS.value).upper()
            invited_parties = [str(i).lower() for i in list(c.get("invited_parties") or [])]

            rules_raw = terms.get("rules") if isinstance(terms, dict) else None
            has_rules = isinstance(rules_raw, list) and any(isinstance(x, dict) for x in rules_raw)
            normalized_trigger_policy = self._normalize_trigger_policy(
                kind=kind,
                has_rules=has_rules,
                trigger_policy=c.get("trigger_policy"),
            )

            specs.append(
                {
                    "contract_id": contract_id,
                    "kind": kind,
                    "title": title,
                    "terms": terms,
                    "terms_json": json.dumps(terms, ensure_ascii=False),
                    "status": ContractStatus.DRAFT.value,
                    "has_rules": bool(has_rules),
                    "trigger_policy": normalized_trigger_policy,
                    "parties": parties,
                    "required_signers": required_signers,
                    "signatures": [],
                    "participation_mode": participation_mode,
                    "invited_parties": invited_parties,
                    "created_at": now.isoformat(),
                    "updated_at": now.isoformat(),
                }
            )

        for spec in specs:
            sqlite_create_contract(
                contract_id=spec["contract_id"],
                kind=spec["kind"],
                title=spec["title"],
                terms=spec["terms"],
                parties=spec["parties"],
                required_signers=spec["required_signers"],
                invited_parties=spec["invited_parties"],
                creator_id=str(actor_id).lower(),
                participation_mode=spec["participation_mode"],
                has_rules=bool(spec["has_rules"]),
                trigger_policy=spec["trigger_policy"],
                now=now,
            )

        for spec in specs:
            payload = ContractCreatedPayload(
                contract_id=spec["contract_id"],
                kind=spec["kind"],
                title=spec["title"],
                terms=spec["terms"],
                parties=spec["parties"],
                required_signers=spec["required_signers"],
                created_at=now,
            )
            env = EventEnvelope[ContractCreatedPayload](
                event_type=EventType.CONTRACT_CREATED,
                occurred_at=now,
                correlation_id=uuid4(),
                actor=EventActor(user_id=actor_id),
                payload=payload,
            )
            self._event_store.append(EventEnvelopeJson.from_envelope(env))

        return [spec["contract_id"] for spec in specs]

    def join_contract(self, *, contract_id: str, joiner: str) -> None:
        now = economic_now()

        joiner_norm = str(joiner or "").strip().lower()
        contract = sqlite_get_contract(contract_id)
        if contract is None:
            raise ValueError("contract not found or not joinable")
        if contract.status in {"SETTLED", "DEFAULTED", "TERMINATED", "FAILED", "SUSPENDED"}:
            raise ValueError("contract is no longer joinable")
        already_party = joiner_norm in {str(p).strip().lower() for p in (contract.parties or [])}
        invited = {str(p).strip().lower() for p in (contract.invited_parties or [])}
        mode = str(contract.participation_mode or "ALL_SIGNERS").upper()
        if not already_party:
            if joiner_norm not in invited and not (mode == "OPT_IN" and not invited):
                raise ValueError("joiner is not invited to this contract")
            self._assert_actor_may_initiate(joiner, action="join a contract")

        ok = sqlite_join_contract(contract_id, joiner_norm)
        if not ok:
            raise ValueError("contract not found or not joinable")

        payload = ContractJoinedPayload(contract_id=contract_id, joiner=joiner, joined_at=now)
        env = EventEnvelope[ContractJoinedPayload](
            event_type=EventType.CONTRACT_JOINED,
            occurred_at=now,
            correlation_id=uuid4(),
            actor=EventActor(user_id=joiner),
            payload=payload,
        )
        self._event_store.append(EventEnvelopeJson.from_envelope(env))

    def create_proposal(
        self,
        *,
        contract_id: str,
        proposal_type: str,
        proposer: str,
        details: Dict[str, Any],
    ) -> str:
        now = economic_now()
        proposal_id = str(uuid4())

        contract = sqlite_get_contract(contract_id)
        if contract is None:
            raise ValueError("contract not found")
        if str(proposer).strip().lower() not in {str(p).strip().lower() for p in (contract.parties or [])}:
            raise ValueError("only contract parties can create proposals")
        ptype = str(proposal_type or "").strip().upper()
        if ptype == "AMEND" and contract.status not in {"DRAFT", "SIGNED"}:
            raise ValueError("amendments require a draft or signed contract")
        if ptype in {"TERMINATE", "FAIL", "SUSPEND"} and contract.status in {
            "SETTLED", "DEFAULTED", "TERMINATED", "FAILED",
        }:
            raise ValueError("contract is already final")
        self._assert_actor_may_initiate(proposer, action="create a proposal")

        sqlite_create_proposal(
            proposal_id=proposal_id,
            contract_id=contract_id,
            proposal_type=ptype,
            proposer=str(proposer).strip().lower(),
            details=details,
            now=now,
        )

        payload = ContractProposalCreatedPayload(
            contract_id=contract_id,
            proposal_id=proposal_id,
            proposal_type=ptype,
            proposer=proposer,
            details=details,
            created_at=now,
        )
        env = EventEnvelope[ContractProposalCreatedPayload](
            event_type=EventType.CONTRACT_PROPOSAL_CREATED,
            occurred_at=now,
            correlation_id=uuid4(),
            actor=EventActor(user_id=proposer),
            payload=payload,
        )
        self._event_store.append(EventEnvelopeJson.from_envelope(env))
        return proposal_id

    def approve_proposal(
        self,
        *,
        contract_id: str,
        proposal_id: str,
        approver: str,
    ) -> Dict[str, Any]:
        now = economic_now()

        proposal = sqlite_get_proposal(proposal_id)
        if proposal is None or proposal.contract_id != contract_id:
            raise ValueError("proposal not found")

        contract = sqlite_get_contract(contract_id)
        if contract is None:
            raise ValueError("contract not found")
        ptype = str(proposal.proposal_type or "").strip().upper()
        if ptype == "AMEND" and contract.status not in {"DRAFT", "SIGNED"}:
            raise ValueError("contract terms are immutable in the current status")
        if ptype in {"TERMINATE", "FAIL", "SUSPEND"} and contract.status in {
            "SETTLED", "DEFAULTED", "TERMINATED", "FAILED",
        }:
            raise ValueError("contract is already final")
        approver_norm = str(approver or "").strip().lower()
        if approver_norm not in {str(p).strip().lower() for p in (contract.parties or [])}:
            raise ValueError("only contract parties can approve proposals")
        self._assert_actor_may_initiate(approver, action="approve a proposal")

        updated_proposal = sqlite_add_proposal_approval(proposal_id, approver_norm)
        if updated_proposal is None:
            raise ValueError("proposal not found")

        all_approved = set(contract.parties).issubset(set(updated_proposal.approvals))

        new_status = contract.status
        if all_approved:
            proposal_type = ptype
            if proposal_type == "SUSPEND":
                new_status = "SUSPENDED"
            elif proposal_type == "TERMINATE":
                new_status = "TERMINATED"
            elif proposal_type == "FAIL":
                new_status = "FAILED"
            elif proposal_type == "AMEND":
                try:
                    details = json.loads(proposal.details_json)
                    new_terms = details.get("terms", {})
                    new_status = contract.status
                    if new_terms:
                        sqlite_save_contract_terms(contract_id, new_terms, now=now)
                except Exception:
                    pass

            if new_status != contract.status:
                sqlite_update_contract_status(contract_id, new_status, now=now)

        payload = ContractProposalApprovedPayload(
            contract_id=contract_id,
            proposal_id=proposal_id,
            approver=approver,
            approved_at=now,
        )
        env = EventEnvelope[ContractProposalApprovedPayload](
            event_type=EventType.CONTRACT_PROPOSAL_APPROVED,
            occurred_at=now,
            correlation_id=uuid4(),
            actor=EventActor(user_id=approver),
            payload=payload,
        )
        self._event_store.append(EventEnvelopeJson.from_envelope(env))

        return {"applied": all_approved, "contract_status": new_status, "proposal_type": proposal.proposal_type}

    def sign_contract(self, *, contract_id: str, signer: str) -> ContractStatus:
        now = economic_now()

        contract_id = str(contract_id).strip()
        signer = str(signer).lower()

        contract = sqlite_get_contract(contract_id)
        if contract is None:
            raise ValueError("contract not found or not signable")

        if contract.status not in ("DRAFT", "SIGNED"):
            raise ValueError("contract not in signable state")

        eligible = {
            str(p).strip().lower()
            for p in list(contract.parties or [])
            + list(contract.required_signers or [])
            + list(contract.invited_parties or [])
        }
        if signer not in eligible:
            raise ValueError("signer is not a party or invited signer of this contract")
        self._assert_actor_may_initiate(signer, action="sign a contract")

        ok = sqlite_sign_contract(contract_id, signer, now=now)
        if not ok:
            raise ValueError("contract not found or not signable")

        required = set(contract.required_signers)
        signed_parties = set((sqlite_get_contract(contract_id) or contract).signed_parties)
        all_signed = required.issubset(signed_parties)

        if all_signed:
            sqlite_update_contract_status(contract_id, ContractStatus.SIGNED.value, now=now)

        contract = sqlite_get_contract(contract_id)
        status = contract.status if contract else "DRAFT"

        payload = ContractSignedPayload(contract_id=contract_id, signer=signer, signed_at=now)
        env = EventEnvelope[ContractSignedPayload](
            event_type=EventType.CONTRACT_SIGNED,
            occurred_at=now,
            correlation_id=uuid4(),
            actor=EventActor(user_id=signer),
            payload=payload,
        )
        self._event_store.append(EventEnvelopeJson.from_envelope(env))
        return ContractStatus(status)

    def activate_contract(self, *, contract_id: str, actor_id: str) -> None:
        now = economic_now()

        contract = sqlite_get_contract(contract_id)
        if contract is None or contract.status != "SIGNED":
            raise ValueError("contract not found or not signed")
        self._assert_trigger_authorized(contract, actor_id=actor_id, action="activate")
        self._assert_actor_may_initiate(actor_id, action="activate a contract")
        # Reject unsigned payer legs before the contract can become ACTIVE,
        # even if the clause was stored via update_contract_terms/AMEND or
        # predates this authorization rule.
        self._assert_contract_debit_authorized(contract)
        # Restricted attestation references (if any) must be well-formed before
        # activation.  Contracts without them are unaffected; malformed bindings,
        # duplicate digests or unbound/illegal references raise before the
        # status change and event below.
        try:
            activation_terms: Any = (
                json.loads(contract.terms_json) if contract.terms_json else {}
            )
        except (TypeError, json.JSONDecodeError):
            activation_terms = {}
        self._validate_attestation_terms(activation_terms, contract_id=contract_id)

        sqlite_update_contract_status(contract_id, "ACTIVE", now=now, activated_at=now)

        payload = ContractActivatedPayload(contract_id=contract_id, activated_at=now)
        env = EventEnvelope[ContractActivatedPayload](
            event_type=EventType.CONTRACT_ACTIVATED,
            occurred_at=now,
            correlation_id=uuid4(),
            actor=EventActor(user_id=actor_id),
            payload=payload,
        )
        self._event_store.append(EventEnvelopeJson.from_envelope(env))

    @contextmanager
    def _atomic_contract_mutation(self) -> Iterator[Any]:
        """在独立事务或现有外层事务的 savepoint 中执行合约变更。"""
        if is_transaction_active():
            conn = get_connection()
            with savepoint(conn):
                yield conn
        else:
            with transaction() as conn:
                yield conn

    @staticmethod
    def _acquire_contract_write_lock(contract_id: str) -> None:
        """事务内第一条语句先争取写锁，确保后续读取到最新已提交状态。"""
        conn = get_connection()
        conn.execute(
            "UPDATE contracts SET updated_at = updated_at WHERE contract_id = ? AND status = ?",
            (contract_id, ContractStatus.ACTIVE.value),
        )

    def settle_contract(self, *, contract_id: str, actor_id: str) -> None:
        now = economic_now()
        affected_accounts: List[str] = [actor_id]

        with self._atomic_contract_mutation():
            # 先拿写锁再读取，避免并发事务基于旧快照重复执行资金划转。
            self._acquire_contract_write_lock(contract_id)

            contract = sqlite_get_contract(contract_id)
            if contract is None:
                raise ValueError("contract not found")
            self._assert_trigger_authorized(contract, actor_id=actor_id, action="settle")

            status = contract.status
            if status == ContractStatus.SETTLED.value:
                return
            if status == ContractStatus.DEFAULTED.value:
                raise ValueError("contract defaulted")
            if status != ContractStatus.ACTIVE.value:
                raise ValueError("contract not active")

            terms_json = contract.terms_json
            try:
                terms = json.loads(terms_json)
            except json.JSONDecodeError as exc:
                raise ValueError("invalid contract terms") from exc

            # Re-check every outgoing leg before any ledger/status/event write;
            # this also blocks old ACTIVE contracts or terms changed after
            # signing.  Authorization failure is not an economic default.
            self._assert_contract_debit_authorized(contract, terms=terms)

            transfers_raw = terms.get("transfers")
            if not isinstance(transfers_raw, list) or not transfers_raw:
                raise ValueError("contract transfers missing")

            default_policy = terms.get("default_policy") if isinstance(terms, dict) else None
            scaled, fill_ratio, shortfall_by_from, transfer_evidence = self._plan_transfers(
                transfers_raw,
                default_policy=default_policy if isinstance(default_policy, dict) else None,
                now=now,
            )

            settlement_event_id = str(uuid4())
            if scaled:
                apply_contract_transfers(transfers=scaled, event_id=settlement_event_id)

            for t in scaled:
                affected_accounts.append(t.from_account_id)
                affected_accounts.append(t.to_account_id)

            new_status = (
                ContractStatus.SETTLED.value
                if fill_ratio >= 1.0 - 1e-9
                else ContractStatus.DEFAULTED.value
            )
            sqlite_update_contract_status(contract_id, new_status, now=now)

            # Same evidence shape as run_rules (quantity_reads / availability /
            # shortfall / scaled_legs) plus the clause-version digest and the
            # deterministic completion basis.  Manual settlements have no rule
            # runs: runs_before/runs_after stay None; the single top-level
            # settlement identity is this event's settlement_event_id.
            settlement_evidence: Dict[str, Any] = {
                **self._terms_evidence_fields(terms),
                "transfer_evidence": transfer_evidence,
                "runs_before": None,
                "runs_after": None,
                "completes_contract": bool(new_status == ContractStatus.SETTLED.value),
            }

            if new_status == ContractStatus.DEFAULTED.value:
                payload = ContractDefaultedPayload(
                    contract_id=contract_id,
                    settlement_event_id=settlement_event_id,
                    fill_ratio=float(fill_ratio),
                    shortfall_by_from=shortfall_by_from,
                    defaulted_at=now,
                    **settlement_evidence,
                )
                env = EventEnvelope[ContractDefaultedPayload](
                    event_type=EventType.CONTRACT_DEFAULTED,
                    occurred_at=now,
                    correlation_id=uuid4(),
                    actor=EventActor(user_id=actor_id),
                    payload=payload,
                )
                self._event_store.append(EventEnvelopeJson.from_envelope(env))

            payload = ContractSettledPayload(
                contract_id=contract_id,
                settlement_event_id=settlement_event_id,
                settled_at=now,
                **settlement_evidence,
            )
            env = EventEnvelope[ContractSettledPayload](
                event_type=EventType.CONTRACT_SETTLED,
                occurred_at=now,
                correlation_id=uuid4(),
                actor=EventActor(user_id=actor_id),
                payload=payload,
            )
            self._event_store.append(EventEnvelopeJson.from_envelope(env))

        self._refresh_settlement_for_accounts(affected_accounts)

    def run_rules(self, *, contract_id: str, actor_id: str) -> Dict[str, Any]:
        """Run due rules for one contract as a single atomic transaction.

        Returns a small execution summary (``executed_rules``,
        ``evaluated_rules``, ``deferred_rules``) for scheduler/audit callers;
        economic effects remain exactly those of the transaction (payments,
        rule state, events, contract status).  A rule whose attestation
        dependency is temporarily unavailable because of a system computation
        failure is *deferred*: no transfer, no ``runs`` increment, no default
        or settlement; the remaining rules continue.  Callers that ignore the
        return value keep their previous behaviour.
        """

        now = economic_now()
        affected_accounts: List[str] = [actor_id]
        summary: Dict[str, Any] = {
            "contract_id": contract_id,
            "deferred": False,
            "deferred_rules": [],
            "evaluated_rules": [],
            "executed_rules": [],
        }

        # 一次 run_rules 是一个事务：读取合同状态、规则状态、划拨、事件、
        # 计数、违约与合同终态在同一事务内提交或一起回滚。先拿写锁再读取，
        # 避免并发事务基于旧快照重复执行同一条规则。
        with self._atomic_contract_mutation():
            self._acquire_contract_write_lock(contract_id)

            contract = sqlite_get_contract(contract_id)
            if contract is None:
                raise ValueError("contract not found")
            self._assert_trigger_authorized(contract, actor_id=actor_id, action="run_rules")

            status = contract.status
            if status == ContractStatus.SETTLED.value:
                return summary
            if status == ContractStatus.DEFAULTED.value:
                raise ValueError("contract defaulted")
            if status != ContractStatus.ACTIVE.value:
                raise ValueError("contract not active")

            terms_json = contract.terms_json
            try:
                terms = json.loads(terms_json)
            except json.JSONDecodeError as exc:
                raise ValueError("invalid contract terms") from exc

            # Re-check every outgoing leg (top-level and all rules) before any
            # rule executes.  A legacy/tampered ACTIVE contract with an
            # unsigned payer is rejected with zero side effects and is not
            # marked DEFAULTED.
            self._assert_contract_debit_authorized(contract, terms=terms)
            # Validate the restricted attestation surface before any rule runs.
            # Any malformed binding, duplicate digest, unbound reference,
            # arithmetic/quantity use or over-budget condition raises here, so
            # the transaction (ledger, rights, events, rule state) rolls back
            # with no payment or status change.  Legacy terms are a no-op.
            attestation_spec = self._validate_attestation_terms(
                terms, contract_id=contract_id
            )
            attestation_refs = None
            if attestation_spec.has_attestation:
                from ifrontier.services import attestation_contract_refs as attestation_refs
            # One fresh per-execution failure/claims snapshot shared by every
            # rule/ref in this run_rules call (never cached across ticks).
            dependency_snapshot = (
                attestation_refs.new_dependency_snapshot()
                if attestation_refs is not None
                else None
            )

            rules_raw = terms.get("rules")
            if rules_raw is None:
                raise ValueError("contract rules missing")
            if not isinstance(rules_raw, list):
                raise ValueError("contract rules invalid")

            has_exec_rules = any(isinstance(x, dict) for x in rules_raw)
            if not has_exec_rules:
                sqlite_set_contract_has_rules(contract_id, False)
                return summary

            terms_evidence_fields = self._terms_evidence_fields(terms)
            rule_state_json = contract.rule_state_json
            try:
                rule_state = json.loads(rule_state_json) if rule_state_json else {}
            except json.JSONDecodeError as exc:
                raise ValueError("invalid contract rule_state") from exc
            if not isinstance(rule_state, dict):
                raise ValueError("invalid contract rule_state")

            state_changed = False
            defaulted = False
            scheduled_actor = self._is_system_actor(actor_id)
            # One read-only check per contract: during a whole-cycle
            # certification failure the impact scope is unknown, so rules of a
            # contract that declares/references attestation are deferred
            # conservatively (contracts without any attestation reference run
            # normally).  Local per-case failures are checked precisely per
            # binding inside ``evaluate_ref``.
            cycle_deferred = bool(
                attestation_refs is not None
                and attestation_refs.attestation_cycle_deferred(
                    snapshot=dependency_snapshot
                )
            )
            # Empty tuple when the contract has no attestation surface: legacy
            # contracts never import the module and their exceptions are not
            # intercepted here (only ``AttestationDependencyPending`` defers).
            pending_exc_type: Any = (
                attestation_refs.AttestationDependencyPending
                if attestation_refs is not None
                else ()
            )
            for rule in rules_raw:

                if not isinstance(rule, dict):
                    raise ValueError("invalid rule")
                rule_id = str(rule.get("rule_id") or "")
                if not rule_id:
                    raise ValueError("rule_id missing")

                schedule = rule.get("schedule") or {"type": "once"}
                if not isinstance(schedule, dict):
                    raise ValueError("invalid schedule")

                st = rule_state.get(rule_id) or {}
                if not isinstance(st, dict):
                    raise ValueError("invalid rule_state")

                if not should_run(
                    schedule,
                    st,
                    now=now,
                    activated_at=contract.activated_at
                    or contract.status_changed_at
                    or contract.created_at,
                ):
                    # Scheduler ticks evaluate every active rule each round;
                    # not-yet-due rules must not grow the event log.  A player
                    # manually triggering the rule still gets a readable reason.
                    if not scheduled_actor:
                        runs_unchanged = int(st.get("runs") or 0)
                        payload = ContractRuleExecutedPayload(
                            contract_id=contract_id,
                            rule_id=rule_id,
                            evaluated=False,
                            executed=False,
                            reason="schedule blocked",
                            settlement_event_id=None,
                            executed_at=now,
                            **terms_evidence_fields,
                            runs_before=runs_unchanged,
                            runs_after=runs_unchanged,
                            completes_contract=None,
                        )
                        env = EventEnvelope[ContractRuleExecutedPayload](
                            event_type=EventType.CONTRACT_RULE_EXECUTED,
                            occurred_at=now,
                            correlation_id=uuid4(),
                            actor=EventActor(user_id=actor_id),
                            payload=payload,
                        )
                        self._event_store.append(EventEnvelopeJson.from_envelope(env))
                    continue

                condition = rule.get("condition", True)
                condition_norm = self._normalize_condition_expr(condition, contract_id=contract_id)
                cond_trace: Dict[str, Any] = {}
                # Fresh per-condition read context (budget is per condition).
                # None for legacy contracts so their evaluation path is unchanged.
                attestation_ctx = (
                    attestation_spec.new_context(
                        contract_id=contract_id,
                        as_of=now,
                        dependency_snapshot=dependency_snapshot,
                    )
                    if attestation_spec.has_attestation
                    else None
                )
                if cycle_deferred:
                    # Whole-cycle certification failure: defer without
                    # evaluating any condition, transfer, runs increment or
                    # default/settlement.  Only contracts with attestation
                    # bindings/references reach this branch.
                    deferred_entry = {
                        "rule_id": rule_id,
                        "refs": list(attestation_spec.refs),
                        "reason": "attestation_cycle_failed",
                    }
                    summary["deferred"] = True
                    summary["deferred_rules"].append(deferred_entry)
                    if not scheduled_actor:
                        self._emit_deferred_rule_event(
                            contract_id=contract_id,
                            rule_id=rule_id,
                            actor_id=actor_id,
                            now=now,
                            defer_reason="attestation_cycle_failed",
                            pending_refs=[
                                {"ref": ref, "reason": "attestation_cycle_failed"}
                                for ref in attestation_spec.refs
                            ],
                            terms_evidence_fields=terms_evidence_fields,
                            runs_unchanged=int(st.get("runs") or 0),
                        )
                    continue
                try:
                    cond_ok = bool(
                        eval_condition(
                            condition_norm, trace=cond_trace, attestation=attestation_ctx
                        )
                    )
                except pending_exc_type as pending:
                    # Local system failure affecting this rule's binding: the
                    # condition result is unknown, so defer this rule only.
                    # No transfer, runs increment, default or settlement.
                    deferred_entry = {
                        "rule_id": rule_id,
                        "refs": [pending.ref],
                        "reason": pending.failure_kind,
                    }
                    summary["deferred"] = True
                    summary["deferred_rules"].append(deferred_entry)
                    if not scheduled_actor:
                        self._emit_deferred_rule_event(
                            contract_id=contract_id,
                            rule_id=rule_id,
                            actor_id=actor_id,
                            now=now,
                            defer_reason="attestation_computation_pending",
                            pending_refs=[pending.safe_evidence()],
                            terms_evidence_fields=terms_evidence_fields,
                            runs_unchanged=int(st.get("runs") or 0),
                        )
                    continue
                condition_evidence: Dict[str, Any] = {"result": bool(cond_ok), **cond_trace}
                if not cond_ok:
                    summary["evaluated_rules"].append(rule_id)
                    if not scheduled_actor:
                        runs_unchanged = int(st.get("runs") or 0)
                        payload = ContractRuleExecutedPayload(
                            contract_id=contract_id,
                            rule_id=rule_id,
                            evaluated=True,
                            executed=False,
                            reason="condition false",
                            settlement_event_id=None,
                            executed_at=now,
                            condition_evidence=condition_evidence,
                            **terms_evidence_fields,
                            runs_before=runs_unchanged,
                            runs_after=runs_unchanged,
                            completes_contract=None,
                        )
                        env = EventEnvelope[ContractRuleExecutedPayload](
                            event_type=EventType.CONTRACT_RULE_EXECUTED,
                            occurred_at=now,
                            correlation_id=uuid4(),
                            actor=EventActor(user_id=actor_id),
                            payload=payload,
                        )
                        self._event_store.append(EventEnvelopeJson.from_envelope(env))
                    continue

                actions = rule.get("actions") or {}
                if not isinstance(actions, dict):
                    raise ValueError("invalid actions")

                default_policy = terms.get("default_policy") if isinstance(terms, dict) else None
                scaled, fill_ratio, shortfall_by_from, transfer_evidence = self._plan_transfers(
                    actions.get("transfers"),
                    default_policy=default_policy if isinstance(default_policy, dict) else None,
                    now=now,
                )

                settlement_event_id = str(uuid4())
                if scaled:
                    apply_contract_transfers(transfers=scaled, event_id=settlement_event_id)

                for t in scaled:
                    affected_accounts.append(t.from_account_id)
                    affected_accounts.append(t.to_account_id)

                if fill_ratio < 1.0 - 1e-9:
                    defaulted = True

                runs_before = int(st.get("runs") or 0)
                runs = runs_before + 1
                st["runs"] = runs
                st["last_run_at"] = now.isoformat()
                rule_state[rule_id] = st
                state_changed = True
                # Later rules in this same transaction may read
                # ``contract.runs``; an uncommitted write on this connection is
                # visible to them while a failures still roll everything back.
                sqlite_save_contract_rule_state(contract_id, rule_state)

                # Deterministic completion basis: only an execution that leaves
                # every rule exhausted (and did not default) can make the
                # contract SETTLED.  A defaulted or still-unexhausted run is
                # recorded as False; non-executed attempts record None above.
                rule_defaulted = fill_ratio < 1.0 - 1e-9
                completes_contract = (
                    False
                    if rule_defaulted
                    else self._all_rules_exhausted(rules_raw, rule_state)
                )
                summary["evaluated_rules"].append(rule_id)
                summary["executed_rules"].append(rule_id)
                payload = ContractRuleExecutedPayload(
                    contract_id=contract_id,
                    rule_id=rule_id,
                    evaluated=True,
                    executed=True,
                    reason=None,
                    settlement_event_id=settlement_event_id,
                    executed_at=now,
                    condition_evidence=condition_evidence,
                    transfer_evidence=transfer_evidence,
                    **terms_evidence_fields,
                    runs_before=runs_before,
                    runs_after=runs,
                    completes_contract=completes_contract,
                )
                env = EventEnvelope[ContractRuleExecutedPayload](
                    event_type=EventType.CONTRACT_RULE_EXECUTED,
                    occurred_at=now,
                    correlation_id=uuid4(),
                    actor=EventActor(user_id=actor_id),
                    payload=payload,
                )
                self._event_store.append(EventEnvelopeJson.from_envelope(env))

                if defaulted:
                    payload = ContractDefaultedPayload(
                        contract_id=contract_id,
                        settlement_event_id=settlement_event_id,
                        fill_ratio=float(fill_ratio),
                        shortfall_by_from=shortfall_by_from,
                        defaulted_at=now,
                    )
                    env = EventEnvelope[ContractDefaultedPayload](
                        event_type=EventType.CONTRACT_DEFAULTED,
                        occurred_at=now,
                        correlation_id=uuid4(),
                        actor=EventActor(user_id=actor_id),
                        payload=payload,
                    )
                    self._event_store.append(EventEnvelopeJson.from_envelope(env))
                    break

            if defaulted:
                sqlite_update_contract_status(
                    contract_id, ContractStatus.DEFAULTED.value, now=now
                )
            else:
                if self._all_rules_exhausted(rules_raw, rule_state):
                    sqlite_update_contract_status(
                        contract_id, ContractStatus.SETTLED.value, now=now
                    )

        # 只在事务成功提交后刷新账户估值与状态；若处于外层事务中，
        # 回滚时这些同一连接上的写入也会一起回滚，且此处不发送任何通知。
        self._refresh_settlement_for_accounts(affected_accounts)
        return summary

    def _emit_deferred_rule_event(
        self,
        *,
        contract_id: str,
        rule_id: str,
        actor_id: str,
        now: Any,
        defer_reason: str,
        pending_refs: List[Dict[str, Any]],
        terms_evidence_fields: Dict[str, Any],
        runs_unchanged: int,
    ) -> None:
        """Manual-trigger receipt for a rule deferred on certification state.

        Mirrors the existing manual "schedule blocked"/"condition false"
        receipts (same event type/payload shape) so a player who manually
        triggers the rule sees why nothing was paid, without leaking case ids,
        claim ids, material ids or working-paper content.  Never written by the
        system scheduler (which would spam one event per tick).
        """

        payload = ContractRuleExecutedPayload(
            contract_id=contract_id,
            rule_id=rule_id,
            evaluated=False,
            executed=False,
            reason="attestation pending",
            settlement_event_id=None,
            executed_at=now,
            condition_evidence={
                "deferred": True,
                "defer_reason": defer_reason,
                "pending_refs": list(pending_refs),
                "reads": [],
                "comparisons": [],
            },
            **terms_evidence_fields,
            runs_before=runs_unchanged,
            runs_after=runs_unchanged,
            completes_contract=None,
        )
        env = EventEnvelope[ContractRuleExecutedPayload](
            event_type=EventType.CONTRACT_RULE_EXECUTED,
            occurred_at=now,
            correlation_id=uuid4(),
            actor=EventActor(user_id=actor_id),
            payload=payload,
        )
        self._event_store.append(EventEnvelopeJson.from_envelope(env))

    def get_contract(self, *, contract_id: str) -> Dict[str, Any]:
        """获取单个合约的详细信息"""
        contract = sqlite_get_contract(contract_id)
        if contract is None:
            raise ValueError("contract not found")

        return {
            "contract_id": contract.contract_id,
            "kind": contract.kind,
            "title": contract.title,
            "terms": json.loads(contract.terms_json) if contract.terms_json else {},
            "status": contract.status,
            "parties": contract.parties,
            "required_signers": contract.required_signers,
            "invited_parties": contract.invited_parties,
            "has_rules": contract.has_rules,
            "rule_state": json.loads(contract.rule_state_json) if contract.rule_state_json else {},
            "created_at": contract.created_at,
            "activated_at": contract.activated_at,
            "settled_at": contract.settled_at,
        }

    def update_contract_terms(self, *, contract_id: str, terms: Dict[str, Any], actor_id: str) -> None:
        """更新合约条款"""
        contract = sqlite_get_contract(contract_id)
        if contract is None:
            raise ValueError("contract not found")
        if str(actor_id or "").strip().lower() not in {
            str(p).strip().lower() for p in (contract.parties or [])
        }:
            raise ValueError("only contract parties can update terms")
        self._assert_actor_may_initiate(actor_id, action="update contract terms")

        if contract.status not in (ContractStatus.DRAFT.value, ContractStatus.SIGNED.value):
            raise ValueError("contract cannot be modified in current status")

        sqlite_save_contract_terms(contract_id, terms, now=economic_now())

    def invite_to_contract(self, *, contract_id: str, invitee: str, actor_id: str) -> None:
        """邀请玩家加入合约"""
        from ifrontier.domain.events.payloads import ContractInvitedPayload

        contract = sqlite_get_contract(contract_id)
        if contract is None:
            raise ValueError("contract not found")

        from ifrontier.infra.sqlite.contracts import invite_to_contract as sqlite_invite_to_contract
        now = economic_now()
        ok = sqlite_invite_to_contract(contract_id, str(invitee).lower(), now=now)
        if not ok:
            raise ValueError("failed to invite to contract")

        payload = ContractInvitedPayload(
            contract_id=contract_id,
            invitee=invitee,
            invited_by=actor_id,
            invited_at=now,
        )
        env = EventEnvelope[ContractInvitedPayload](
            event_type=EventType.CONTRACT_INVITED,
            occurred_at=now,
            correlation_id=uuid4(),
            actor=EventActor(user_id=actor_id),
            payload=payload,
        )
        self._event_store.append(EventEnvelopeJson.from_envelope(env))

    def list_pending_contracts(self, *, limit: int = 50) -> List[Dict[str, Any]]:
        """列出所有待处理的合约（DRAFT, SIGNED, ACTIVE 状态）"""
        from ifrontier.infra.sqlite.contracts import list_pending_contracts as sqlite_list_pending_contracts

        records = sqlite_list_pending_contracts(limit=int(limit))
        out = []
        for r in records:
            out.append({
                "contract_id": r.contract_id,
                "kind": r.kind,
                "title": r.title,
                "terms": json.loads(r.terms_json) if r.terms_json else {},
                "status": r.status,
                "parties": r.parties,
                "required_signers": r.required_signers,
                "invited_parties": r.invited_parties,
                "has_rules": r.has_rules,
                "created_at": r.created_at,
                "activated_at": r.activated_at,
                "settled_at": r.settled_at,
            })
        return out

    def terminate_contract(self, *, contract_id: str, actor_id: str, reason: str = "") -> None:
        """强制终止合约"""
        from ifrontier.domain.events.payloads import ContractTerminatedPayload

        contract = sqlite_get_contract(contract_id)
        if contract is None:
            raise ValueError("contract not found")

        if contract.status not in (ContractStatus.ACTIVE.value, ContractStatus.SIGNED.value, ContractStatus.DRAFT.value):
            raise ValueError("contract cannot be terminated in current status")

        new_status = ContractStatus.TERMINATED.value
        now = economic_now()
        sqlite_update_contract_status(contract_id, new_status, now=now)

        payload = ContractTerminatedPayload(
            contract_id=contract_id,
            terminated_by=actor_id,
            reason=reason,
            terminated_at=now,
        )
        env = EventEnvelope[ContractTerminatedPayload](
            event_type=EventType.CONTRACT_TERMINATED,
            occurred_at=now,
            correlation_id=uuid4(),
            actor=EventActor(user_id=actor_id),
            payload=payload,
        )
        self._event_store.append(EventEnvelopeJson.from_envelope(env))

    def get_contract_rule_state(self, *, contract_id: str) -> Dict[str, Any]:
        """获取合约规则执行状态"""
        contract = sqlite_get_contract(contract_id)
        if contract is None:
            raise ValueError("contract not found")

        try:
            rule_state = json.loads(contract.rule_state_json) if contract.rule_state_json else {}
        except json.JSONDecodeError:
            rule_state = {}

        return rule_state

    def reset_contract_rule_state(self, *, contract_id: str, actor_id: str) -> None:
        """重置合约规则执行状态"""
        contract = sqlite_get_contract(contract_id)
        if contract is None:
            raise ValueError("contract not found")

        if contract.status != ContractStatus.DRAFT.value:
            raise ValueError("can only reset rule state in DRAFT status")

        sqlite_save_contract_rule_state(contract_id, {})
