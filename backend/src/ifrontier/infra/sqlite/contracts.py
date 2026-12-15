from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from uuid import uuid4

from ifrontier.infra.sqlite.db import get_connection
from ifrontier.services.game_time import economic_now


def _stamp_utc(now: datetime | None = None) -> datetime:
    """Economic clock timestamp for contract records (legacy naive values = UTC)."""
    dt = now if now is not None else economic_now()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass
class ContractRecord:
    contract_id: str
    kind: str
    title: str
    terms_json: str
    status: str
    created_at: str
    updated_at: str
    parties_json: str
    required_signers_json: str
    participation_mode: str
    has_rules: bool
    trigger_policy_json: str
    rule_state_json: str
    signed_parties_json: str
    invited_parties_json: str
    signed_at: Optional[str]
    signed_by: Optional[str]
    creator_id: Optional[str]
    invited_by: Optional[str]
    invited_at: Optional[str]
    status_changed_at: Optional[str]
    activated_at: Optional[str] = None
    
    # Helper properties to deserialize JSON fields
    @property
    def parties(self) -> List[str]:
        try:
            return json.loads(self.parties_json) if self.parties_json else []
        except json.JSONDecodeError:
            return []

    @property
    def required_signers(self) -> List[str]:
        try:
            return json.loads(self.required_signers_json) if self.required_signers_json else []
        except json.JSONDecodeError:
            return []

    @property
    def invited_parties(self) -> List[str]:
        try:
            return json.loads(self.invited_parties_json) if self.invited_parties_json else []
        except json.JSONDecodeError:
            return []

    @property
    def signed_parties(self) -> List[str]:
        try:
            return json.loads(self.signed_parties_json) if self.signed_parties_json else []
        except json.JSONDecodeError:
            return []

    @property
    def rule_state(self) -> Dict[str, Any]:
        try:
            return json.loads(self.rule_state_json) if self.rule_state_json else {}
        except json.JSONDecodeError:
            return {}

    @property
    def trigger_policy(self) -> Dict[str, Any]:
        try:
            return json.loads(self.trigger_policy_json) if self.trigger_policy_json else {}
        except json.JSONDecodeError:
            return {}

    @property
    def settled_at(self) -> Optional[str]:
        """Settlement time is the last status transition while SETTLED."""
        if str(self.status or "").upper() == "SETTLED":
            return self.status_changed_at
        return None


@dataclass
class ProposalRecord:
    proposal_id: str
    contract_id: str
    proposal_type: str
    proposer: str
    details_json: str
    approvals_json: str
    created_at: str
    
    @property
    def details(self) -> Dict[str, Any]:
        try:
            return json.loads(self.details_json) if self.details_json else {}
        except json.JSONDecodeError:
            return {}
            
    @property
    def approvals(self) -> List[str]:
        try:
            return json.loads(self.approvals_json) if self.approvals_json else []
        except json.JSONDecodeError:
            return []

def init_contracts_schema() -> None:
    conn = get_connection()
    cur = conn.cursor()

    cur.executescript(
        """
        CREATE TABLE IF NOT EXISTS contracts (
            contract_id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            title TEXT NOT NULL,
            terms_json TEXT,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            parties_json TEXT,
            required_signers_json TEXT,
            participation_mode TEXT,
            has_rules INTEGER NOT NULL DEFAULT 0,
            trigger_policy_json TEXT,
            rule_state_json TEXT,
            signed_parties_json TEXT,
            invited_parties_json TEXT,
            signed_at TEXT,
            signed_by TEXT,
            creator_id TEXT,
            invited_by TEXT,
            invited_at TEXT,
            status_changed_at TEXT,
            activated_at TEXT,
            scheduler_order INTEGER
        );

        CREATE INDEX IF NOT EXISTS idx_contracts_status ON contracts(status);
        CREATE INDEX IF NOT EXISTS idx_contracts_parties ON contracts(parties_json);

        CREATE TABLE IF NOT EXISTS proposals (
            proposal_id TEXT PRIMARY KEY,
            contract_id TEXT NOT NULL,
            proposal_type TEXT NOT NULL,
            proposer TEXT NOT NULL,
            details_json TEXT,
            approvals_json TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY(contract_id) REFERENCES contracts(contract_id)
        );
        
        CREATE INDEX IF NOT EXISTS idx_proposals_contract ON proposals(contract_id);
        """
    )

    conn.commit()

    cur.execute("PRAGMA table_info(contracts)")
    columns = [row[1] for row in cur.fetchall()]
    if "trigger_policy_json" not in columns:
        try:
            cur.execute("ALTER TABLE contracts ADD COLUMN trigger_policy_json TEXT")
            conn.commit()
        except Exception:
            pass
    if "activated_at" not in columns:
        try:
            cur.execute("ALTER TABLE contracts ADD COLUMN activated_at TEXT")
            conn.commit()
        except Exception:
            pass
    if "scheduler_order" not in columns:
        try:
            cur.execute("ALTER TABLE contracts ADD COLUMN scheduler_order INTEGER")
            conn.commit()
        except Exception:
            pass


def create_contract(
    contract_id: str,
    kind: str,
    title: str,
    terms: Dict[str, Any],
    parties: List[str],
    required_signers: List[str],
    invited_parties: List[str] = None,
    creator_id: str = None,
    participation_mode: str = "ALL_SIGNERS",
    has_rules: bool = False,
    trigger_policy: Dict[str, Any] | None = None,
    now: datetime | None = None,
) -> None:
    conn = get_connection()
    now = _stamp_utc(now).isoformat()
    
    terms_json = json.dumps(terms, ensure_ascii=False)
    parties_json = json.dumps(parties, ensure_ascii=False)
    required_signers_json = json.dumps(required_signers, ensure_ascii=False)
    invited_parties_json = json.dumps(invited_parties or [], ensure_ascii=False)
    trigger_policy_json = json.dumps(trigger_policy or {}, ensure_ascii=False)
    
    with conn:
        conn.execute(
            """
            INSERT INTO contracts (
                contract_id, kind, title, terms_json, status, created_at, updated_at,
                parties_json, required_signers_json, participation_mode, has_rules,
                trigger_policy_json, rule_state_json, signed_parties_json, invited_parties_json,
                creator_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                contract_id, kind, title, terms_json, "DRAFT", now, now,
                parties_json, required_signers_json, str(participation_mode or "ALL_SIGNERS").upper(), 1 if has_rules else 0,
                trigger_policy_json, "{}", "[]", invited_parties_json,
                creator_id
            ),
        )


def get_contract(contract_id: str) -> Optional[ContractRecord]:
    conn = get_connection()
    row = conn.execute("SELECT * FROM contracts WHERE contract_id = ?", (contract_id,)).fetchone()
    if row is None:
        return None

    return ContractRecord(
        contract_id=row["contract_id"],
        kind=row["kind"],
        title=row["title"],
        terms_json=row["terms_json"],
        status=row["status"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        parties_json=row["parties_json"],
        required_signers_json=row["required_signers_json"],
        participation_mode=row["participation_mode"],
        has_rules=bool(row["has_rules"]),
        trigger_policy_json=row["trigger_policy_json"],
        rule_state_json=row["rule_state_json"],
        signed_parties_json=row["signed_parties_json"],
        invited_parties_json=row["invited_parties_json"],
        signed_at=row["signed_at"],
        signed_by=row["signed_by"],
        creator_id=row["creator_id"],
        invited_by=row["invited_by"],
        invited_at=row["invited_at"],
        status_changed_at=row["status_changed_at"],
        activated_at=row["activated_at"] if "activated_at" in row.keys() else None,
    )


def get_contract_as_dict(contract_id: str) -> Optional[Dict[str, Any]]:
    """获取合约详情（字典格式），用于调试端点"""
    conn = get_connection()
    row = conn.execute("SELECT * FROM contracts WHERE contract_id = ?", (contract_id,)).fetchone()
    if row is None:
        return None
    return dict(row)


def _identity_variants(identity: Optional[str]) -> set[str]:
    """Return the canonical exact identities for a player reference.

    Player accounts are stored as ``user:<name>`` while some legacy writers use
    the raw short name.  Map between the two conventions *exactly*; never use
    substring matching (``'user:ali'`` must not match ``'user:alice'``).
    """
    ident = str(identity or "").strip().lower()
    if not ident:
        return set()
    variants = {ident}
    if ident.startswith("user:"):
        plain = ident[len("user:") :]
        if plain:
            variants.add(plain)
    else:
        variants.add(f"user:{ident}")
    return variants


def _exact_actor_clause(identities: set[str]) -> tuple[str, List[str]]:
    """Build an SQL predicate for contracts related to one exact identity set."""
    ordered = sorted(identities)
    placeholders = ",".join("?" for _ in ordered)
    clause = (
        f"(creator_id IN ({placeholders})"
        f" OR (json_valid(parties_json) AND EXISTS ("
        f"SELECT 1 FROM json_each(contracts.parties_json) "
        f"WHERE lower(CAST(value AS TEXT)) IN ({placeholders})))"
        f" OR (json_valid(required_signers_json) AND EXISTS ("
        f"SELECT 1 FROM json_each(contracts.required_signers_json) "
        f"WHERE lower(CAST(value AS TEXT)) IN ({placeholders})))"
        f" OR (json_valid(invited_parties_json) AND EXISTS ("
        f"SELECT 1 FROM json_each(contracts.invited_parties_json) "
        f"WHERE lower(CAST(value AS TEXT)) IN ({placeholders})))"
        f" OR (json_valid(signed_parties_json) AND EXISTS ("
        f"SELECT 1 FROM json_each(contracts.signed_parties_json) "
        f"WHERE lower(CAST(value AS TEXT)) IN ({placeholders}))))"
    )
    return clause, ordered * 5


def list_contracts_for_player(player_id: str, limit: int = 50) -> List[ContractRecord]:
    conn = get_connection()
    identities = _identity_variants(player_id)
    if not identities:
        return []
    clause, params = _exact_actor_clause(identities)
    rows = conn.execute(
        f"""
        SELECT * FROM contracts
        WHERE {clause}
        ORDER BY created_at DESC
        LIMIT ?
        """,
        (*params, int(limit)),
    ).fetchall()

    return [
        ContractRecord(
            contract_id=r["contract_id"],
            kind=r["kind"],
            title=r["title"],
            terms_json=r["terms_json"],
            status=r["status"],
            created_at=r["created_at"],
            updated_at=r["updated_at"],
            parties_json=r["parties_json"],
            required_signers_json=r["required_signers_json"],
            participation_mode=r["participation_mode"],
            has_rules=bool(r["has_rules"]),
            trigger_policy_json=r["trigger_policy_json"],
            rule_state_json=r["rule_state_json"],
            signed_parties_json=r["signed_parties_json"],
            invited_parties_json=r["invited_parties_json"],
            signed_at=r["signed_at"],
            signed_by=r["signed_by"],
            creator_id=r["creator_id"],
            invited_by=r["invited_by"],
            invited_at=r["invited_at"],
            status_changed_at=r["status_changed_at"],
        )
        for r in rows
    ]


def update_contract_status(
    contract_id: str,
    new_status: str,
    *,
    now: datetime | None = None,
    activated_at: datetime | None = None,
) -> None:
    conn = get_connection()
    stamp_dt = _stamp_utc(now)
    stamp = stamp_dt.isoformat()
    with conn:
        if str(new_status).upper() == "ACTIVE":
            activation_stamp = activated_at or stamp_dt
            if activation_stamp.tzinfo is None:
                activation_stamp = activation_stamp.replace(tzinfo=timezone.utc)
            conn.execute(
                "UPDATE contracts SET status = ?, status_changed_at = ?, updated_at = ?, "
                "activated_at = COALESCE(activated_at, ?) WHERE contract_id = ?",
                (
                    new_status,
                    stamp,
                    stamp,
                    activation_stamp.astimezone(timezone.utc).isoformat(),
                    contract_id,
                ),
            )
        else:
            conn.execute(
                "UPDATE contracts SET status = ?, status_changed_at = ?, updated_at = ? WHERE contract_id = ?",
                (new_status, stamp, stamp, contract_id),
            )


def set_contract_has_rules(contract_id: str, has_rules: bool) -> None:
    conn = get_connection()
    with conn:
        conn.execute(
            "UPDATE contracts SET has_rules = ? WHERE contract_id = ?",
            (1 if has_rules else 0, contract_id),
        )


def save_contract_rule_state(contract_id: str, rule_state: Dict[str, Any]) -> None:
    conn = get_connection()
    rule_state_json = json.dumps(rule_state, ensure_ascii=False)
    with conn:
        conn.execute(
            "UPDATE contracts SET rule_state_json = ? WHERE contract_id = ?",
            (rule_state_json, contract_id),
        )


def save_contract_terms(
    contract_id: str, terms: Dict[str, Any], *, now: datetime | None = None
) -> None:
    conn = get_connection()
    terms_json = json.dumps(terms, ensure_ascii=False)
    with conn:
        conn.execute(
            "UPDATE contracts SET terms_json = ?, updated_at = ? WHERE contract_id = ?",
            (terms_json, _stamp_utc(now).isoformat(), contract_id),
        )


def join_contract(contract_id: str, joiner: str) -> bool:
    conn = get_connection()
    contract = get_contract(contract_id)
    if contract is None:
        return False
    
    parties = contract.parties
    if joiner not in parties:
        parties.append(joiner)
        parties_json = json.dumps(parties, ensure_ascii=False)
        
        with conn:
            conn.execute(
                "UPDATE contracts SET parties_json = ? WHERE contract_id = ?",
                (parties_json, contract_id),
            )
    return True


def sign_contract(contract_id: str, signer: str, *, now: datetime | None = None) -> bool:
    conn = get_connection()
    contract = get_contract(contract_id)
    if contract is None:
        return False
        
    signed_parties = contract.signed_parties
    if signer not in signed_parties:
        signed_parties.append(signer)
        signed_parties_json = json.dumps(signed_parties, ensure_ascii=False)
        now = _stamp_utc(now).isoformat()
        
        with conn:
            conn.execute(
                "UPDATE contracts SET signed_parties_json = ?, signed_at = ?, signed_by = ?, updated_at = ? WHERE contract_id = ?",
                (signed_parties_json, now, signer, now, contract_id),
            )
    return True


def invite_to_contract(contract_id: str, invitee: str, *, now: datetime | None = None) -> bool:
    conn = get_connection()
    contract = get_contract(contract_id)
    if contract is None:
        return False
        
    invited = contract.invited_parties
    if invitee not in invited:
        invited.append(invitee)
        invited_parties_json = json.dumps(invited, ensure_ascii=False)
        invited_at = _stamp_utc(now).isoformat()
        
        with conn:
            conn.execute(
                "UPDATE contracts SET invited_parties_json = ?, invited_at = ? WHERE contract_id = ?",
                (invited_parties_json, invited_at, contract_id),
            )
    return True


def list_pending_contracts(limit: int = 50) -> List[ContractRecord]:
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT * FROM contracts 
        WHERE status IN ('DRAFT', 'SIGNED', 'ACTIVE')
        ORDER BY created_at DESC 
        LIMIT ?
        """,
        (limit,),
    ).fetchall()

    return [
        ContractRecord(
            contract_id=r["contract_id"],
            kind=r["kind"],
            title=r["title"],
            terms_json=r["terms_json"],
            status=r["status"],
            created_at=r["created_at"],
            updated_at=r["updated_at"],
            parties_json=r["parties_json"],
            required_signers_json=r["required_signers_json"],
            participation_mode=r["participation_mode"],
            has_rules=bool(r["has_rules"]),
            trigger_policy_json=r["trigger_policy_json"],
            rule_state_json=r["rule_state_json"],
            signed_parties_json=r["signed_parties_json"],
            invited_parties_json=r["invited_parties_json"],
            signed_at=r["signed_at"],
            signed_by=r["signed_by"],
            creator_id=r["creator_id"],
            invited_by=r["invited_by"],
            invited_at=r["invited_at"],
            status_changed_at=r["status_changed_at"],
        )
        for r in rows
    ]


def list_contracts_with_rules(limit: int = 50) -> List[ContractRecord]:
    """获取所有处于 ACTIVE 状态且有规则的合约，用于规则引擎调度"""
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT * FROM contracts
        WHERE status = 'ACTIVE' AND has_rules = 1
          AND (
              CASE
                  WHEN json_valid(trigger_policy_json)
                  THEN COALESCE(
                      json_extract(trigger_policy_json, '$.run_rules.execution_mode'),
                      'MANUAL_OR_SCHEDULED'
                  )
                  ELSE 'MANUAL_OR_SCHEDULED'
              END
          ) IN ('SCHEDULED', 'MANUAL_OR_SCHEDULED')
        ORDER BY
            CASE WHEN scheduler_order IS NULL THEN 0 ELSE 1 END,
            scheduler_order ASC,
            contract_id ASC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()

    return [
        ContractRecord(
            contract_id=r["contract_id"],
            kind=r["kind"],
            title=r["title"],
            terms_json=r["terms_json"],
            status=r["status"],
            created_at=r["created_at"],
            updated_at=r["updated_at"],
            parties_json=r["parties_json"],
            required_signers_json=r["required_signers_json"],
            participation_mode=r["participation_mode"],
            has_rules=bool(r["has_rules"]),
            trigger_policy_json=r["trigger_policy_json"],
            rule_state_json=r["rule_state_json"],
            signed_parties_json=r["signed_parties_json"],
            invited_parties_json=r["invited_parties_json"],
            signed_at=r["signed_at"],
            signed_by=r["signed_by"],
            creator_id=r["creator_id"],
            invited_by=r["invited_by"],
            invited_at=r["invited_at"],
            status_changed_at=r["status_changed_at"],
        )
        for r in rows
    ]


def mark_contracts_scheduled(contract_ids: List[str]) -> None:
    """Rotate the scheduler cursor after a batch, independent of run outcome.

    Even a contract whose rules consistently fail must move to the back of the
    queue so it cannot starve other scheduled contracts in the room.
    """
    ids = [str(cid) for cid in contract_ids if str(cid or "").strip()]
    if not ids:
        return
    conn = get_connection()
    with conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(scheduler_order), 0) AS max_order FROM contracts"
        ).fetchone()
        base = int(row["max_order"] or 0)
        for offset, contract_id in enumerate(ids, start=1):
            conn.execute(
                "UPDATE contracts SET scheduler_order = ? "
                "WHERE contract_id = ? AND status = 'ACTIVE' AND has_rules = 1",
                (base + offset, contract_id),
            )


# Proposal related functions - also imported in services/contracts.py

def create_proposal(
    proposal_id: str,
    contract_id: str,
    proposal_type: str,
    proposer: str,
    details: Dict[str, Any],
    *,
    now: datetime | None = None,
) -> None:
    conn = get_connection()
    details_json = json.dumps(details, ensure_ascii=False)
    now = _stamp_utc(now).isoformat()
    with conn:
        conn.execute(
            """
            INSERT INTO proposals (proposal_id, contract_id, proposal_type, proposer, details_json, approvals_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (proposal_id, contract_id, proposal_type, proposer, details_json, "[]", now),
        )

def get_proposal(proposal_id: str) -> Optional[ProposalRecord]:
    conn = get_connection()
    row = conn.execute("SELECT * FROM proposals WHERE proposal_id = ?", (proposal_id,)).fetchone()
    if row is None:
        return None

    return ProposalRecord(
        proposal_id=row["proposal_id"],
        contract_id=row["contract_id"],
        proposal_type=row["proposal_type"],
        proposer=row["proposer"],
        details_json=row["details_json"],
        approvals_json=row["approvals_json"],
        created_at=row["created_at"],
    )

def add_proposal_approval(proposal_id: str, approver: str) -> Optional[ProposalRecord]:
    conn = get_connection()
    proposal = get_proposal(proposal_id)
    if proposal is None:
        return None
    
    approvals = proposal.approvals
    if approver not in approvals:
        approvals.append(approver)
        approvals_json = json.dumps(approvals, ensure_ascii=False)
        
        with conn:
            conn.execute(
                "UPDATE proposals SET approvals_json = ? WHERE proposal_id = ?",
                (approvals_json, proposal_id),
            )
            
    return get_proposal(proposal_id)


def list_contracts_by_actor(
    actor_id: str | None = None,
    actor_id_plain: str | None = None,
    creator_id: str | None = None,
    status: str | None = None,
    limit: int = 50
) -> List[Dict[str, Any]]:
    """根据 actor_id 查询合约列表，用于 API 端点"""
    conn = get_connection()

    # 只接受明确的精确主体；缺省/空值不能退化成“列出全部合约”。
    identities: set[str] = set()
    for value in (actor_id, actor_id_plain, creator_id):
        identities |= _identity_variants(value)
    if not identities:
        return []

    where_clause, params = _exact_actor_clause(identities)

    if status is not None:
        where_clause = f"({where_clause}) AND status = ?"
        params.append(status.upper())

    params.append(limit)

    rows = conn.execute(
        f"""
        SELECT contract_id, title, kind, status, created_at, creator_id,
               parties_json, required_signers_json, signed_parties_json, trigger_policy_json
        FROM contracts
        WHERE {where_clause}
        ORDER BY created_at DESC
        LIMIT ?
        """,
        params
    ).fetchall()
    
    result = []
    for r in rows:
        import json
        result.append({
            "contract_id": r["contract_id"],
            "title": r["title"],
            "kind": r["kind"],
            "status": r["status"],
            "created_at": r["created_at"],
            "creator_id": r["creator_id"],
            "parties": json.loads(r["parties_json"] or "[]"),
            "required_signers": json.loads(r["required_signers_json"] or "[]"),
            "signatures": json.loads(r["signed_parties_json"] or "[]"),
            "trigger_policy": json.loads(r["trigger_policy_json"] or "{}"),
        })
    return result
