from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, List
from .sources import (
    SCHEMA_VERSION,
    _denial,
    _empty_rights,
    _finite,
    _iso,
    _norm,
    _parse_dt,
    _public_redaction,
)


def explain_public_history(*, as_of: Any = None) -> Dict[str, Any]:
    """Strictly public, deterministic history summary for performance/model input.

    Only chronicle entries with an explicit boolean ``public is True`` are
    exposed.  It deliberately does not inherit
    ``BlueGoldScenarioService.get_public_chronicle``'s legacy default-open
    behaviour for entries with a missing ``public`` flag (see the audit note in
    the delivery report).  Internal news ids, host inputs, private reviews and
    balances are never read into the output.
    """

    if as_of is not None and _parse_dt(as_of) is None:
        raise ValueError("invalid as_of")
    as_of_dt = _parse_dt(as_of) if as_of is not None else None
    state = None
    try:
        from ifrontier.services.bluegold import BlueGoldScenarioService

        state = BlueGoldScenarioService().get_state()
    except Exception:
        state = None
    raw_entries = state.get("chronicle") if isinstance(state, dict) else None
    public_entries: List[Dict[str, Any]] = []
    if isinstance(raw_entries, list):
        for index, entry in enumerate(raw_entries):
            if not isinstance(entry, dict):
                continue
            if entry.get("public") is not True:
                continue
            at_raw = entry.get("at")
            at_dt = _parse_dt(at_raw)
            published = _parse_dt(entry.get("published_at", at_raw))
            if as_of_dt is not None and (
                at_dt is None or at_dt > as_of_dt or published is None or published > as_of_dt
            ):
                continue
            public_entries.append(
                {
                    "seq": int(entry.get("seq")) if isinstance(entry.get("seq"), int) else index + 1,
                    "at": at_raw,
                    "kind": str(entry.get("kind") or ""),
                    "text": str(entry.get("text") or ""),
                }
            )
    kinds: Dict[str, int] = defaultdict(int)
    for entry in public_entries:
        kinds[entry["kind"]] += 1
    model_input = {
        "public_only": True,
        "entries": [
            {"at": entry["at"], "kind": entry["kind"], "text": entry["text"]}
            for entry in public_entries
        ],
        "note": "下游演出/模型只应收到这些公开材料；本模块不调用模型、不读取私人字段。",
    }
    summary = (
        f"公开历史共 {len(public_entries)} 条，按原始顺序："
        + ("；".join(f"{entry['at']} [{entry['kind']}] {entry['text']}" for entry in public_entries) if public_entries else "无")
        + "。"
    )
    return {
        "schema": SCHEMA_VERSION,
        "explanation": "public_history",
        "audience": "public",
        "observer": "public",
        "as_of": _iso(as_of_dt) if as_of_dt is not None else None,
        "status": "ok",
        "summary": summary,
        "entries": public_entries,
        "entry_count": len(public_entries),
        "sequence": [entry["kind"] for entry in public_entries],
        "kind_counts": dict(sorted(kinds.items())),
        "performance_hints": [
            {"at": entry["at"], "kind": entry["kind"], "text": entry["text"]}
            for entry in public_entries
        ],
        "model_input": model_input,
        "claims": {
            "only_explicit_public_entries": True,
            "contains_internal_ids": False,
            "contains_private_reviews_or_balances": False,
        },
        "evidence": [
            {"kind": "public_chronicle_entry", "seq": entry["seq"], "at": entry["at"], "kind": entry["kind"]}
            for entry in public_entries
        ],
        "coverage": {
            "complete": True,
            "explicit_public_only": True,
            "notes": [
                "只读取 chronicle 中 public 严格为 True 且 at<=as_of 的条目。",
                "缺 public 标记的旧条目默认不公开；与 bluegold.get_public_chronicle 的缺省放行行为不同，旧条目需单独审计后再显式标记。",
                "未读取 host inputs、私人复盘、账户余额、新闻内部 id。",
            ],
        },
    }


def explain_role_review(
    role: str,
    *,
    observer: str,
    as_of: Any = None,
    audience: str = "private",
) -> Dict[str, Any]:
    """Read one bluegold role's own review/history (private, role-scoped).

    Historical cutoffs before the review was generated return an empty
    "not yet available" envelope rather than leaking future review text.
    """

    explanation = "role_review"
    if audience != "private":
        return _public_redaction(explanation, as_of=as_of)
    if as_of is not None and _parse_dt(as_of) is None:
        raise ValueError("invalid as_of")
    as_of_dt = _parse_dt(as_of) if as_of is not None else None
    try:
        from ifrontier.services.bluegold import ACTORS, ROLES, ROLE_LABELS
    except Exception:
        return _denial(explanation, observer, as_of=as_of_dt)
    role_norm = str(role or "").strip().lower()
    if role_norm not in ROLES:
        return _denial(explanation, observer, as_of=as_of_dt)
    actor = ACTORS[role_norm]
    if _norm(observer) != _norm(actor):
        return _denial(explanation, observer, as_of=as_of_dt)
    state = None
    try:
        from ifrontier.services.bluegold import BlueGoldScenarioService

        state = BlueGoldScenarioService().get_state()
    except Exception:
        state = None
    if not isinstance(state, dict):
        return {
            "schema": SCHEMA_VERSION,
            "explanation": explanation,
            "audience": "private",
            "observer": str(observer),
            "role": role_norm,
            "as_of": _iso(as_of_dt) if as_of_dt is not None else None,
            "status": "no_scenario",
            "summary": "当前没有可复盘的蓝金场景；不能提供个人复盘或已知/未知义务。",
            "changes": [],
            "rights": _empty_rights(),
            "obligations": {
                "known": [],
                "unknown": [{"code": "no_scenario", "message": "没有场景记录。"}],
                "independent_debt": {"status": "unknown", "amount": None, "claim": "not_asserted"},
            },
            "unknowns": [{"code": "no_scenario", "message": "没有场景记录。"}],
            "evidence": [],
            "coverage": {
                "complete": True,
                "full_historical_evidence": False,
                "degraded": False,
                "missing": [],
                "notes": ["没有场景时返回空复盘；不推断任何经济事实。"],
            },
            "assertions": {"can_claim_money_arrived": False, "can_claim_still_owed": False},
        }
    outcome_raw = state.get("outcome") if isinstance(state.get("outcome"), dict) else {}
    finalized_at = _parse_dt(outcome_raw.get("finalized_at")) if outcome_raw.get("finalized_at") else None
    if as_of_dt is not None and (finalized_at is None or as_of_dt < finalized_at):
        return {
            "schema": SCHEMA_VERSION,
            "explanation": explanation,
            "audience": "private",
            "observer": str(observer),
            "role": role_norm,
            "role_label": ROLE_LABELS.get(role_norm),
            "as_of": _iso(as_of_dt),
            "status": "not_yet_available_at_cutoff",
            "summary": "知识截止点之前个人复盘尚未生成；不展示未来才产生的复盘、结果或私人事实。",
            "changes": [],
            "rights": _empty_rights(),
            "obligations": {
                "known": [],
                "unknown": [{"code": "review_not_yet_generated", "message": "截止点前尚无个人复盘。"}],
                "independent_debt": {"status": "unknown", "amount": None, "claim": "not_asserted"},
            },
            "unknowns": [{"code": "review_not_yet_generated", "message": "截止点前尚无个人复盘。"}],
            "evidence": [],
            "coverage": {
                "complete": False,
                "full_historical_evidence": False,
                "degraded": False,
                "missing": ["review_not_yet_generated"],
                "notes": ["历史回看不泄露未来复盘。"],
            },
            "assertions": {"can_claim_money_arrived": False, "can_claim_still_owed": False},
        }
    history = (state.get("personal_history") or {}).get(role_norm)
    if not isinstance(history, dict):
        return {
            "schema": SCHEMA_VERSION,
            "explanation": explanation,
            "audience": "private",
            "observer": str(observer),
            "role": role_norm,
            "role_label": ROLE_LABELS.get(role_norm),
            "as_of": _iso(as_of_dt) if as_of_dt is not None else None,
            "status": "not_finalized",
            "summary": "场景尚未结算；个人复盘与结果尚未生成。",
            "changes": [],
            "rights": _empty_rights(),
            "obligations": {
                "known": [],
                "unknown": [{"code": "review_not_finalized", "message": "复盘尚未生成。"}],
                "independent_debt": {"status": "unknown", "amount": None, "claim": "not_asserted"},
            },
            "unknowns": [{"code": "review_not_finalized", "message": "复盘尚未生成。"}],
            "evidence": [],
            "coverage": {
                "complete": False,
                "full_historical_evidence": False,
                "degraded": False,
                "missing": ["review_not_finalized"],
                "notes": ["不提前展示未生成的复盘。"],
            },
            "assertions": {"can_claim_money_arrived": False, "can_claim_still_owed": False},
        }
    review_text = str(history.get("review_text") or "")
    role_outcome = history.get("outcome") if isinstance(history.get("outcome"), dict) else {}
    cash_delta = _finite(role_outcome.get("cash_delta"))
    final_cash = _finite(role_outcome.get("final_project_cash"))
    changes = []
    if cash_delta is not None:
        changes.append(
            {
                "scope": f"{role_norm} project account (role outcome)",
                "asset_type": "CASH",
                "symbol": "CASH",
                "delta": cash_delta,
                "unit": "credit",
                "source": "bluegold.personal_history.<role>.outcome.cash_delta",
            }
        )
    knowns: List[Dict[str, Any]] = []
    if isinstance(history.get("knows"), list):
        for item in history["knows"]:
            if isinstance(item, dict):
                knowns.append({"fact": item.get("fact"), "source": item.get("source")})
    unknowns = [
        {
            "code": "other_roles_private_facts_not_visible",
            "message": "其他角色的私人简报、合同、收款与复盘不在本视角；公开历史请另查公开视图。",
        },
        {
            "code": "independent_debt_not_modeled",
            "message": "个人复盘不能证明独立债务/原债/抵销；系统没有相应登记。",
        },
        {
            "code": "subjective_intent_not_recorded",
            "message": "记录文本中的动机/判断是既有叙述，不能当作已证事实。",
        },
    ]
    return {
        "schema": SCHEMA_VERSION,
        "explanation": explanation,
        "audience": "private",
        "observer": str(observer),
        "role": role_norm,
        "role_label": ROLE_LABELS.get(role_norm),
        "as_of": _iso(as_of_dt) if as_of_dt is not None else None,
        "status": "ok",
        "summary": review_text or "（复盘文本为空）",
        "recorded_review": {
            "text": review_text,
            "source": "bluegold.personal_history.<role>.review_text",
            "note": "既有复盘文本按记录呈现；它是记录/署名说法，不保证逐字准确；结构化字段与账本冲突时以账本/结构化证据为准。",
        },
        "outcome": dict(role_outcome),
        "changes": changes,
        "rights": _empty_rights(),
        "knows": knowns,
        "signed": history.get("signed") or [],
        "refused": history.get("refused") or [],
        "contracts": history.get("contracts") or [],
        "obligations": {
            "known": [
                {
                    "kind": "role_recorded_outcome",
                    "project_succeeded": role_outcome.get("project_succeeded"),
                    "cash_delta": cash_delta,
                    "unit": "credit",
                }
            ],
            "unknown": unknowns,
            "independent_debt": {
                "status": "unknown",
                "amount": None,
                "claim": "not_asserted",
                "reason": "个人复盘不构成独立债务/原债登记。",
            },
        },
        "claims": {
            "can_claim_money_arrived": False,
            "can_claim_still_owed": False,
            "basis": "personal review only; actual payment claims require the receipt explanation / ledger",
        },
        "unknowns": unknowns,
        "evidence": [
            {
                "kind": "personal_history",
                "role": role_norm,
                "source": "bluegold.personal_history.<role>",
                "fields": ["knows", "signed", "refused", "outcome", "review_text"],
            }
        ],
        "coverage": {
            "complete": True,
            "full_historical_evidence": False,
            "degraded": False,
            "missing": [],
            "notes": [
                "只呈现该角色自己的复盘与结果；不读取/返回其他角色私人字段。",
                "复盘文本是既有生成文本；若与账本/结构化结果不一致，以账本/结构化证据为准。",
            ],
        },
    }


__all__ = [
    "SCHEMA_VERSION",
    "compare_account_paths",
    "explain_account_period",
    "explain_contract",
    "explain_contract_execution",
    "explain_public_history",
    "explain_role_review",
    "explain_settlement_event",
]
