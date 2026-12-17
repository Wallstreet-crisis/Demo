from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from typing import Any, Dict, List, Optional, Sequence, Tuple
from .sources import (
    _CREATED_EVENT,
    _canonical,
    _event_actor_id,
    _event_occurred_iso,
    _norm,
    _parse_dt,
)


def _parse_terms_row(row: Any) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if row is None:
        return None, "contract_row_missing"
    raw = getattr(row, "terms_json", None)
    if raw is None:
        return None, "terms_json_missing"
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None, "terms_json_invalid"
    if not isinstance(parsed, dict):
        return None, "terms_json_not_object"
    return parsed, None


def _rule_by_id(terms: Optional[Dict[str, Any]], rule_id: Optional[str]) -> Optional[Dict[str, Any]]:
    if not isinstance(terms, dict) or rule_id is None:
        return None
    rules = terms.get("rules")
    if not isinstance(rules, list):
        return None
    for rule in rules:
        if isinstance(rule, dict) and str(rule.get("rule_id") or "") == str(rule_id):
            return rule
    return None


def _terms_without_memo(terms: Any) -> Any:
    """Operative clause view: memo text is a recorded claim, exposed separately."""

    if isinstance(terms, dict):
        return {key: value for key, value in terms.items() if key != "memo"}
    return terms


_DIGEST_CANONICALIZATION = "json.dumps(terms, sort_keys=True, ensure_ascii=False, separators=(',', ':'))"


def _terms_digest(terms: Any) -> Optional[str]:
    """Stable SHA-256 (hex) of the canonical terms object.

    Must match ``contracts.ContractService._terms_digest``.  A missing or
    malformed terms object yields ``None`` (never a fabricated digest).
    """

    if not isinstance(terms, dict):
        return None
    canonical = _canonical(terms)
    if not canonical:
        return None
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _terms_rules_count(terms: Any) -> Optional[int]:
    if not isinstance(terms, dict):
        return None
    rules = terms.get("rules")
    if not isinstance(rules, list):
        return 0
    return sum(1 for rule in rules if isinstance(rule, dict))


def _build_terms_timeline(
    contract_id: str,
    row: Any,
    events: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    """Reconstruct the clause history we can *prove* from stored events.

    There is no native contract version column.  CONTRACT_CREATED carries the
    initial terms (written in the same transaction as the row).  Approved
    AMEND proposals carry terms in CONTRACT_PROPOSAL_CREATED and become
    effective at the final approval event.  Direct ``update_contract_terms``
    calls emit no event at all, so a current row that differs from the last
    logged snapshot is flagged as an unlogged change with unknown timing.
    """

    current_terms, current_error = _parse_terms_row(row)
    created_events = [e for e in events if e.get("logical_type") == _CREATED_EVENT]
    snapshots: List[Dict[str, Any]] = []
    notes: List[str] = []
    pending_amendments: List[Dict[str, Any]] = []
    proposals: Dict[str, Dict[str, Any]] = {}
    approvals: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for event in events:
        ltype = event.get("logical_type")
        payload = event.get("payload") or {}
        if ltype == "contract.proposal_created":
            pid = str(payload.get("proposal_id") or "")
            if pid:
                proposals[pid] = event
        elif ltype == "contract.proposal_approved":
            pid = str(payload.get("proposal_id") or "")
            if pid:
                approvals[pid].append(event)

    parties: List[str] = []
    created = created_events[0] if created_events else None
    if created is not None:
        payload = created.get("payload") or {}
        parties = [_norm(p) for p in (payload.get("parties") or []) if _norm(p)]
        terms = payload.get("terms")
        if isinstance(terms, dict):
            snapshots.append(
                {
                    "version": "derived:1",
                    "terms": terms,
                    "effective_at": _event_occurred_iso(created),
                    "effective_order": created.get("commit_order"),
                    "source_event_id": created.get("event_id"),
                    "source": "contract.created",
                    "note": "初始条款快照（与创建同事务写入）。",
                }
            )
        else:
            notes.append("CONTRACT_CREATED 事件缺少可解析的 terms 对象。")
    if not parties and row is not None:
        parties = [_norm(p) for p in (getattr(row, "parties", None) or []) if _norm(p)]

    for pid, proposal_event in proposals.items():
        payload = proposal_event.get("payload") or {}
        if str(payload.get("proposal_type") or "").upper() != "AMEND":
            continue
        details = payload.get("details")
        details = details if isinstance(details, dict) else {}
        new_terms = details.get("terms")
        approval_events = sorted(
            approvals.get(pid, []),
            key=lambda e: (e.get("commit_order") if e.get("commit_order") is not None else 0),
        )
        approvers = {
            _norm((e.get("payload") or {}).get("approver") or _event_actor_id(e))
            for e in approval_events
        }
        all_approved = bool(parties) and set(parties).issubset(approvers)
        if not isinstance(new_terms, dict):
            if all_approved:
                notes.append(
                    f"修正案 {pid} 已获通过但未携带 terms 快照；当前条款可能由未被记录的内容改动。"
                )
            continue
        if all_approved and approval_events:
            last = approval_events[-1]
            snapshots.append(
                {
                    "version": "",
                    "terms": new_terms,
                    "effective_at": _event_occurred_iso(last),
                    "effective_order": last.get("commit_order"),
                    "source_event_id": proposal_event.get("event_id"),
                    "approval_event_id": last.get("event_id"),
                    "source": "contract.proposal_created+approved",
                    "note": "修正案在最后一次批准事件时生效。",
                }
            )
        else:
            pending_amendments.append(
                {
                    "proposal_id": pid,
                    "proposal_event_id": proposal_event.get("event_id"),
                    "approvers": sorted(a for a in approvers if a),
                    "parties": parties,
                    "note": "修正案未获全体当事人批准；未作为生效版本。",
                }
            )

    snapshots.sort(
        key=lambda s: (s.get("effective_order") if s.get("effective_order") is not None else -1)
    )
    for index, snapshot in enumerate(snapshots, start=1):
        snapshot["version"] = f"derived:{index}"
        snapshot["terms_sha"] = _canonical(snapshot.get("terms"))

    status = "proven"
    unlogged = False
    if row is None:
        status = "row_missing"
        unlogged = False
        notes.append("合约行缺失；版本只能依事件快照，无法与当前行核对。")
    elif not snapshots:
        status = "no_created_snapshot"
        notes.append("没有可证明的初始条款快照；不能确认历史执行使用了哪一版条款。")
    elif current_error is not None:
        status = "degraded_current_terms"
        notes.append(f"当前合约行条款不可用（{current_error}）；历史版本只能依事件快照。")
    elif _canonical(current_terms) != _canonical(snapshots[-1]["terms"]):
        status = "unlogged_change"
        unlogged = True
        notes.append(
            "当前合约条款与最后一个有事件记录的版本不一致：存在未留事件的条款修改"
            "（update_contract_terms 不写事件，或其后又被直接改写），生效时间不可证明。"
        )
    else:
        notes.append(
            "当前条款与最后一个有事件记录的版本一致；但若旧档曾直接改写后又改回原样，"
            "本方法无法检测这种净变化为零的修改。"
        )

    return {
        "status": status,
        "snapshots": snapshots,
        "current_terms": current_terms,
        "current_terms_error": current_error,
        "current_row_present": row is not None,
        "unlogged_change_detected": unlogged,
        "pending_amendments": pending_amendments,
        "notes": notes,
    }


def _select_terms_for_execution(
    timeline: Dict[str, Any],
    target_event: Dict[str, Any],
) -> Dict[str, Any]:
    """Pick the clause snapshot applicable when ``target_event`` executed."""

    order = target_event.get("commit_order")
    snapshots = timeline.get("snapshots") or []
    status = timeline.get("status")
    if status == "proven":
        eligible = [
            s
            for s in snapshots
            if s.get("effective_order") is not None
            and order is not None
            and int(s["effective_order"]) < int(order)
        ]
        if not eligible:
            return {
                "status": "missing",
                "snapshot": None,
                "version": None,
                "source": None,
                "candidates": [],
                "notes": ["目标执行之前没有可证明生效的条款版本。"],
            }
        chosen = eligible[-1]
        return {
            "status": "proven",
            "snapshot": chosen,
            "terms": chosen.get("terms"),
            "version": chosen.get("version"),
            "source": {
                "event_id": chosen.get("source_event_id"),
                "event_type": "contract.created"
                if chosen.get("source") == "contract.created"
                else "contract.proposal_approved",
                "effective_at": chosen.get("effective_at"),
                "note": "版本标签为本模块按事件顺序派生的 derived:N；数据库没有原生版本列。",
            },
            "candidates": [],
            "notes": ["按事件提交顺序（rowid）选择目标执行之前最后生效的条款快照。"],
        }

    # Anything else: the version in force at the execution is not provable.
    candidates: List[Dict[str, Any]] = []
    if status == "unlogged_change":
        eligible = [
            s
            for s in snapshots
            if s.get("effective_order") is not None
            and order is not None
            and int(s["effective_order"]) < int(order)
        ]
        if eligible:
            candidates.append(
                {
                    "version": eligible[-1]["version"],
                    "source": "last_logged_snapshot_before_target",
                    "terms": eligible[-1]["terms"],
                }
            )
        if timeline.get("current_terms") is not None:
            candidates.append(
                {
                    "version": "current_row",
                    "source": "current_contract_row",
                    "terms": timeline["current_terms"],
                }
            )
        note = "存在未留事件的条款修改，无法证明目标执行时使用的是哪一版；金额只依执行路径。"
    elif status == "row_missing":
        eligible = [
            s
            for s in snapshots
            if s.get("effective_order") is not None
            and order is not None
            and int(s["effective_order"]) < int(order)
        ]
        if eligible:
            candidates.append(
                {
                    "version": eligible[-1]["version"],
                    "source": "event_snapshot_only_row_missing",
                    "terms": eligible[-1]["terms"],
                }
            )
        note = "合约行缺失；只有事件快照，无法核对是否存在未记录修改。"
    elif status == "no_created_snapshot":
        if timeline.get("current_terms") is not None:
            candidates.append(
                {
                    "version": "current_row",
                    "source": "current_contract_row_no_created_event",
                    "terms": timeline["current_terms"],
                }
            )
        note = "缺少 CONTRACT_CREATED 条款快照；无法证明目标执行时的条款版本。"
    else:
        note = "当前条款行不可用或缺失；无法证明目标执行时的条款版本。"
    return {
        "status": "ambiguous",
        "snapshot": None,
        "terms": None,
        "version": None,
        "source": None,
        "candidates": candidates,
        "notes": [note],
    }


def _select_terms_for_time(
    timeline: Dict[str, Any],
    *,
    as_of: Any,
    visible_events: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    """Terms snapshot available at a knowledge cutoff / now (for pending rules)."""

    status = timeline.get("status")
    snapshots = timeline.get("snapshots") or []
    if status == "proven":
        if as_of is None:
            eligible = list(snapshots)
        else:
            as_of_dt = _parse_dt(as_of)
            max_order = max(
                (e.get("commit_order") for e in visible_events if e.get("commit_order") is not None),
                default=None,
            )
            eligible = [
                s
                for s in snapshots
                if s.get("effective_order") is not None
                and max_order is not None
                and int(s["effective_order"]) <= int(max_order)
            ]
            # Events with equal occurred_at are all visible at the cutoff; use
            # committed order only to break ties.  A snapshot approved at the
            # same economic time is considered effective for "state at cutoff".
            if as_of_dt is not None:
                eligible = [
                    s
                    for s in snapshots
                    if s.get("effective_at") is not None
                    and _parse_dt(s.get("effective_at")) is not None
                    and _parse_dt(s.get("effective_at")) <= as_of_dt
                ] or eligible
        if not eligible:
            return {
                "status": "missing",
                "snapshot": None,
                "terms": None,
                "version": None,
                "candidates": [],
                "notes": ["截止点前没有可用的条款快照。"],
            }
        chosen = eligible[-1]
        return {
            "status": "proven",
            "snapshot": chosen,
            "terms": chosen.get("terms"),
            "version": chosen.get("version"),
            "source": {"event_id": chosen.get("source_event_id"), "effective_at": chosen.get("effective_at")},
            "candidates": [],
            "notes": ["按可见事件选择截止点前最后生效的条款快照。"],
        }

    candidates: List[Dict[str, Any]] = []
    if timeline.get("current_terms") is not None and as_of is None:
        candidates.append(
            {"version": "current_row", "source": "current_contract_row", "terms": timeline["current_terms"]}
        )
    return {
        "status": "ambiguous",
        "snapshot": None,
        "terms": None,
        "version": None,
        "source": None,
        "candidates": candidates,
        "notes": ["条款版本不可证明；待执行规则的表述只能按候选版本参考，不用于断言金额或条件。"],
    }


# ---------------------------------------------------------------------------
# Static value / condition analysis (never resolves current state)
# ---------------------------------------------------------------------------
