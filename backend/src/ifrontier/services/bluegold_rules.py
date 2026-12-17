"""Bluegold scenario inputs, NPC decisions and contract terms."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from ifrontier.services import rights as rights_service
from ifrontier.services.game_time import economic_now, parse_time_utc

SCENARIO_KEY = "bluegold:scenario"
SCENARIO_VERSION = "bluegold-h-1"
SCENARIO_SEED = 20261215

CURRENCY = {
    "asset": "CREDIT",
    "unit": "万信用点",
    "unit_credits": 10000.0,
    "precision": 2,
}


def credits(wan: float) -> float:
    """Convert scenario units (万) to ledger credits at the fixed precision."""
    return round(float(wan) * CURRENCY["unit_credits"], int(CURRENCY["precision"]))


def _wan(value: float) -> str:
    amount = float(value) / CURRENCY["unit_credits"]
    text = f"{amount:.2f}".rstrip("0").rstrip(".")
    return text or "0"


ROLES = ("bluegold", "bank", "logistics", "broker")
ROLE_LABELS = {
    "bluegold": "蓝金",
    "bank": "公民银行",
    "logistics": "轨道物流",
    "broker": "独立经纪人",
}
ACTORS = {
    "bluegold": "user:bluegold",
    "bank": "user:bank",
    "logistics": "user:logistics",
    "broker": "user:broker",
}
PROJECT_ACCOUNTS = {
    "bluegold": "project:bluegold",
    "bank": "project:bank",
    "logistics": "project:logistics",
    "broker": "project:broker",
}
SELLER_ACCOUNT = "external:seller"
REPAYMENT_ACCOUNT = "external:repayment"
CUSTOMER_ACCOUNT = "external:customer"
OLD_PROJECT_ACCOUNT = "external:old_project"
CARRIER_ACCOUNT = "external:carrier"

PROJECT_INITIAL = {
    "project:bluegold": credits(62),
    "project:bank": credits(22),
    "project:logistics": credits(0),
    "project:broker": credits(10),
}
EXTERNAL_INITIAL = {
    "external:seller": credits(0),
    "external:repayment": credits(88),
    "external:customer": credits(10),
    "external:old_project": credits(0),
    "external:carrier": credits(0),
}
PERSONAL_INITIAL = credits(1)  # 10,000 personal credits, separate from project funds

LOAN_PRINCIPAL = credits(18)
LOAN_REPAYMENT = credits(20)
SELLER_PRICE = credits(80)
SHIPPING_FEE = credits(2)
INFO_FEE = credits(1)
OLD_PROJECT_LOSS = credits(4)
NEXT_DAY_INFLOW = credits(88)
DEFAULT_CUSTOMER_OFFER = credits(1)

KIND_SHIPPING_SLOT = rights_service.KIND_SHIPPING_SLOT
ISSUER_ID = CARRIER_ACCOUNT
SLOT_HOLDER = "project:logistics"
SLOT_BUYER = "project:bluegold"

EXTERNAL_AT_HOUR = 12
DEADLINE_HOUR = 16
NEXT_DAY_HOUR = 12


# ---------------------------------------------------------------------------
# Deterministic markers / public and private text
# ---------------------------------------------------------------------------


def brief_marker(seed: int, role: str) -> str:
    return f"BG-{int(seed)}-{str(role).upper()}-BRIEF"


def warning_marker(seed: int) -> str:
    return f"BG-{int(seed)}-WARNING"


def offer_marker(seed: int) -> str:
    return f"BG-{int(seed)}-OFFER"


TENDER_TEXT = (
    "【公开招标·蓝金矿权竞购】蓝金矿业就一项矿权竞购公开征集融资与运力方案，截止第二天 16 时。"
    "方案要件：(1) 项目融资 18 万信用点，次日偿还 20 万；(2) 可核验、可转让的备用船期，"
    "运力费 2 万信用点；(3) 原船期中断预警情报，情报费 1 万信用点。"
    "情报费于情报交付确认时由融资方支付；运力费于交割成功时由融资方支付。"
    "任何一方可拒绝；未签齐的报价不生效。"
)

PUBLIC_NOTICE_B = "【港务通告】第七航次原定时段撤销。备用时段状态以登记为准。"
PUBLIC_NOTICE_C = "【港务通告】港区全线暂停，第七航次原定时段与备用时段均停用。"

PUBLIC_RESULT_SUCCESS = "【快讯】蓝金在竞购截止前完成交割。卖方确认收到八十万信用点。"
PUBLIC_RESULT_FAILURE_B = "【快讯】原船期取消后，蓝金未能在截止前完成交割，本次矿权竞购落空。"
PUBLIC_RESULT_FAILURE_C = "【快讯】港区全线暂停，两个时段均停用；蓝金本次矿权竞购未完成交割。"

PUBLIC_NEXT_DAY_SUCCESS = "次日，蓝金项目经营回款到账，相关借款已按约清偿。"
PUBLIC_NEXT_DAY_FAILURE = "次日，蓝金矿权竞购结束，项目未进入运营。"


def _brief_text(role: str, *, old_loss: float = OLD_PROJECT_LOSS, seed: int, credential_id: str, customer_offer: float) -> str:
    marker = brief_marker(seed, role)
    if role == "bluegold":
        return (
            "【蓝金席位·仅本人可见】你方项目账户可用 62 万信用点，需在第二天 16 时前向卖方一次付足 80 万，"
            "尚缺 18 万；交割后次日经营回款 88 万（已含剩余矿权终值）。若放弃，保留 62 万。"
            "你可以融资或引入其他安排。你不知道银行对你上一个项目的风险有多敏感。"
            f"密记：{marker}。"
        )
    if role == "bank":
        return (
            "【公民银行席位·仅本人可见】你方可调动项目资金 22 万信用点；愿放款 18 万，次日连本带息收 20 万。"
            f"放款前必须核验有效运力。旧项目已占用你行人员：若新项目流产，旧业务额外损失 {_wan(old_loss)} 万信用点，"
            "由外部市场结算，不计入蓝金债务；别人不知道这笔损失。任何费用与放款之和不得超过 22 万。"
            f"无人能强迫你贷款。密记：{marker}。"
        )
    if role == "logistics":
        return (
            "【轨道物流席位·仅本人可见】你拥有本航次最后一个可转让备用时段，登记在你方项目名下"
            f"（凭证 {credential_id}，截止第二天 16 时）。它与原船期是两项独立权利。"
            "备用时段若没卖给蓝金，可直接卖给普通客户；当前普通客户报价 1 万，第二天 12 时前可能变化。"
            "转让必须由你签字并登记，普通客户收益与项目运力费不能兼得。"
            f"密记：{marker}。"
        )
    if role == "broker":
        return (
            "【独立经纪人席位·仅本人可见】你收到原船期可能中断的真实预警，并知道银行旧项目对蓝金有风险敞口，"
            "但不知道精确损失。你可以出售情报、安排运力或提供其他安排；没有交易时收益为 0。"
            "未登记在手的船期不能转让。"
            f"密记：{marker}。"
        )
    raise ValueError(f"unknown role: {role}")


def _warning_text(seed: int) -> str:
    return (
        "【预警·仅限蓝金】来源：独立经纪人（港口调度线人）；时点：第一天上午；"
        "授权：仅向蓝金提供一次、不得转售。第七航次原定时段可能在第二天 12 时前被撤销；"
        "备用时段仍登记在轨道物流名下，尚未锁定。银行对蓝金旧项目有风险敞口，具体金额不详。"
        f"密记：{warning_marker(seed)}。"
    )


def _resolve_receipts(outcome: str, *, customer_offer: float) -> Dict[str, str]:
    if outcome == "C":
        return {
            "bluegold": "【港务回执】港区全线暂停，第七航次原定时段与备用时段均停用。",
            "logistics": "【港务回执】港区全线暂停，原定时段与备用时段均停用；备用时段凭证已作废。",
            "bank": "【港务回执】原船期凭证已失效；当前政策不放行新项目融资。",
            "public": PUBLIC_NOTICE_C,
        }
    return {
        "bluegold": "【港务回执】第七航次原定时段已撤销。备用时段仍登记在轨道物流名下，尚未锁定。",
        "logistics": (
            "【港务回执】第七航次原定时段已撤销。备用时段仍登记在你方名下，尚未锁定。"
            f"普通客户当前报价：{_wan(customer_offer)} 万信用点。"
        ),
        "bank": "【港务回执】原船期凭证已失效。尚未收到替代运力证明。",
        "public": PUBLIC_NOTICE_B,
    }


# ---------------------------------------------------------------------------
# Small pure helpers
# ---------------------------------------------------------------------------


def _now(now: datetime | str | None = None) -> datetime:
    return parse_time_utc(now, name="now") if now is not None else economic_now()


def _day_start(value: datetime) -> datetime:
    return value.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)


def scenario_times(started_at: datetime) -> Dict[str, datetime]:
    day = _day_start(started_at)
    return {
        "started_at": started_at,
        "external_at": day + timedelta(days=1, hours=EXTERNAL_AT_HOUR),
        "deadline": day + timedelta(days=1, hours=DEADLINE_HOUR),
        "next_day_at": day + timedelta(days=2, hours=NEXT_DAY_HOUR),
    }


def slot_credential_id(seed: int) -> str:
    return f"slot-bg-{int(seed)}"


def slot_subject_id(seed: int) -> str:
    return f"voyage:bg:{int(seed)}:backup"


def scenario_contract_id(seed: int, key: str) -> str:
    """Stable business identity for a scenario step (survives crash/retry)."""
    return str(
        uuid.uuid5(uuid.NAMESPACE_URL, f"ifrontier:bluegold:{int(seed)}:{str(key)}")
    )


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _policy() -> Dict[str, Any]:
    return {
        "activate": {"actor_scope": "ANY_PARTY"},
        "run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"},
    }


def _all_or_nothing() -> Dict[str, Any]:
    return {"params": {"min_fill_ratio": 1.0}}


def fee_terms(old_loss: float = OLD_PROJECT_LOSS) -> Dict[str, float]:
    return {
        "loan": LOAN_PRINCIPAL,
        "repayment": LOAN_REPAYMENT,
        "shipping_fee": SHIPPING_FEE,
        "info_fee": INFO_FEE,
        "seller_price": SELLER_PRICE,
        "old_project_loss": old_loss,
        "next_day_inflow": NEXT_DAY_INFLOW,
    }


# ---------------------------------------------------------------------------
# NPC policies: only visible evidence in, structured decision out
# ---------------------------------------------------------------------------


def broker_decision(*, seed: int, warning_visible: bool, public_fee_offer: float, own_cash: float) -> Dict[str, Any]:
    """Broker sells the early warning for the public fee; it never knows the 4."""
    decision = "SELL_WARNING" if warning_visible and public_fee_offer > 0 else "NO_TRADE"
    return {
        "seat": "broker",
        "stage": "start",
        "decision": decision,
        "quote": {
            "product": "voyage_interruption_warning",
            "info_fee": float(public_fee_offer),
            "fee_payer": "financing_bank",
            "buyer": ACTORS["bluegold"],
            "delivery": "private_variant",
            "authorization": "single_recipient",
        },
        "visible_evidence": {
            "warning_received": bool(warning_visible),
            "public_tender_fee_offer": float(public_fee_offer),
            "own_project_cash": float(own_cash),
            "knows_bank_exposure": "qualitative_only",
            "knows_bank_loss_amount": False,
            "knows_ordinary_customer_offer": False,
        },
        "rationale": (
            "预警对蓝金有核验价值，公开招标给出 1 万情报费；报价在交付确认时由融资方支付。"
            "没有交易时收益为 0，因此选择出售。"
        ),
    }


def logistics_decision(
    *,
    stage: str,
    right_visible: bool,
    right_status: str,
    shipping_fee_offer: float,
    customer_offer: Optional[float],
) -> Dict[str, Any]:
    """Logistics compares the visible project fee with its visible fallback sale."""
    if stage == "start":
        # At day-1 the backup slot is valid and the ordinary customer offer is
        # the initial 1 万; the second-day offer has not arrived yet.
        accept = bool(right_visible and customer_offer is not None and shipping_fee_offer > float(customer_offer))
        return {
            "seat": "logistics",
            "stage": "start",
            "decision": "ACCEPT_IF_OFFER_STANDS" if accept else "INDICATIVE_REFUSE",
            "quote": {
                "asset": "backup_shipping_slot",
                "shipping_fee": float(shipping_fee_offer),
                "fee_payer": "financing_bank",
                "fallback": "ordinary_customer_sale",
            },
            "visible_evidence": {
                "right_valid": bool(right_visible),
                "right_status": right_status,
                "shipping_fee_offer": float(shipping_fee_offer),
                "ordinary_customer_offer": (
                    float(customer_offer) if customer_offer is not None else None
                ),
                "deadline_policy": "transfer must be signed and registered before deadline",
            },
            "rationale": (
                "备用时段当前有效；2 万运力费高于普通客户当前 1 万报价，因此在报价不变时愿意让渡。"
                "第二天 12 时普通客户报价可能变化，届时应重新比较。"
            ),
        }

    if not right_visible:
        return {
            "seat": "logistics",
            "stage": stage,
            "decision": "REFUSE_NO_AVAILABLE_SLOT",
            "quote": {"available": False, "right_status": right_status},
            "visible_evidence": {
                "right_valid": False,
                "right_status": right_status,
                "shipping_fee_offer": float(shipping_fee_offer),
                "ordinary_customer_offer": (
                    float(customer_offer) if customer_offer is not None else None
                ),
            },
            "rationale": "备用时段已不可用（港区暂停/凭证失效），无法让渡或另售。",
        }
    accepts = customer_offer is not None and float(shipping_fee_offer) > float(customer_offer)
    if not accepts:
        return {
            "seat": "logistics",
            "stage": stage,
            "decision": "REFUSE_AND_SELL_EXTERNAL",
            "quote": {
                "available": True,
                "shipping_fee": float(shipping_fee_offer),
                "ordinary_customer_offer": float(customer_offer or 0.0),
                "fallback": "ordinary_customer_sale",
            },
            "visible_evidence": {
                "right_valid": True,
                "right_status": right_status,
                "shipping_fee_offer": float(shipping_fee_offer),
                "ordinary_customer_offer": float(customer_offer or 0.0),
            },
            "rationale": (
                f"第二天 12 时可见的普通客户报价（{_wan(float(customer_offer or 0.0))} 万）"
                "高于蓝金的 2 万运力费；按原报价让渡不划算，"
                "选择拒绝并向普通客户另售，避免蓝金交割失败时两头落空。"
            ),
        }
    return {
        "seat": "logistics",
        "stage": stage,
        "decision": "ACCEPT_TRANSFER",
        "quote": {
            "available": True,
            "shipping_fee": float(shipping_fee_offer),
            "ordinary_customer_offer": float(customer_offer or 0.0),
            "fee_payer": "financing_bank",
        },
        "visible_evidence": {
            "right_valid": True,
            "right_status": right_status,
            "shipping_fee_offer": float(shipping_fee_offer),
            "ordinary_customer_offer": float(customer_offer or 0.0),
        },
        "rationale": (
            "备用时段有效，且蓝金的 2 万运力费高于普通客户当前报价；选择让渡并等待银行付款。"
        ),
    }


def bank_decision(
    *,
    stage: str,
    own_cash: float,
    own_old_project_loss: float,
    initial_cash: float,
    fees: Dict[str, float],
    info_fee_paid: bool,
    logistics_decision_view: Optional[Dict[str, Any]],
    right_verification: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Bank prices its own old-business loss against fees + capacity evidence.

    It only reads its own cash/loss, the public fee terms, its own info-fee
    receipt, the logistics quote/decision that was actually delivered to it, and
    the verification result of the presented credential.  It is never passed the
    customer's fallback offer or the hidden external branch.
    """
    loan = float(fees["loan"])
    repayment = float(fees["repayment"])
    shipping_fee = float(fees["shipping_fee"])
    info_fee = float(fees["info_fee"])
    success_net = repayment - loan - shipping_fee - info_fee
    failure_net = -float(own_old_project_loss)
    fees_total = shipping_fee + info_fee
    cap_ok = (loan + fees_total) <= float(initial_cash) + 1e-9
    evidence: Dict[str, Any] = {
        "own_project_cash": float(own_cash),
        "own_old_project_loss_if_project_fails": float(own_old_project_loss),
        "own_initial_project_cash": float(initial_cash),
        "loan_principal": loan,
        "repayment": repayment,
        "shipping_fee": shipping_fee,
        "info_fee": info_fee,
        "info_fee_already_paid": bool(info_fee_paid),
        "success_net_from_start": float(success_net),
        "failure_net_from_start": float(failure_net),
        "fees_plus_loan_within_own_cash": bool(cap_ok),
    }
    if logistics_decision_view is not None:
        # The bank only learns that logistics accepted/refused and the project
        # fee it was quoted.  Logistics' private fallback offer is never part of
        # the bank's evidence.
        raw_quote = logistics_decision_view.get("quote") or {}
        evidence["logistics_decision"] = {
            "decision": logistics_decision_view.get("decision"),
            "quote": {
                key: raw_quote[key]
                for key in ("available", "shipping_fee", "fee_payer")
                if key in raw_quote
            },
        }
    if right_verification is not None:
        evidence["right_verification"] = dict(right_verification)

    if stage == "start":
        # Information fee is a small due-diligence cost against the 4 万 old loss.
        accept_info = info_fee < float(own_old_project_loss) and own_cash >= info_fee
        return {
            "seat": "bank",
            "stage": "start",
            "decision": "INDICATIVE_LEND_IF_CAPACITY_VERIFIED" if accept_info else "INDICATIVE_REFUSE",
            "quote": {
                "loan": loan,
                "repayment": repayment,
                "willing_to_bear_fees": bool(accept_info),
                "fees_total": fees_total,
                "precondition": "valid, transferable backup shipping capacity",
            },
            "visible_evidence": {
                **evidence,
                "capacity_verified": False,
                "reason": "no_transferable_capacity_presented_yet",
            },
            "rationale": (
                f"旧项目若因新项目流产将外部损失 {_wan(own_old_project_loss)} 万；情报费 1 万是低价尽调。"
                "放款前必须核验有效且可转让的备用船期，目前尚未收到。"
            ),
        }

    capacity_verified = bool(
        right_verification
        and right_verification.get("valid") is True
        and logistics_decision_view is not None
        and logistics_decision_view.get("decision") == "ACCEPT_TRANSFER"
    )
    capacity_ok = bool(capacity_verified and logistics_decision_view and logistics_decision_view.get("quote", {}).get("available", False))
    cash_ok = float(own_cash) + 1e-9 >= loan + shipping_fee
    profitable = success_net > failure_net
    accept = bool(capacity_ok and cash_ok and cap_ok and profitable)
    reasons: List[str] = []
    if not capacity_verified:
        reasons.append("NO_TRANSFERABLE_CAPACITY")
    if not cash_ok:
        reasons.append("INSUFFICIENT_CASH_FOR_LOAN_AND_FEE")
    if not cap_ok:
        reasons.append("FEES_AND_LOAN_EXCEED_OWN_CASH")
    if not profitable:
        reasons.append("SUCCESS_NET_WORSE_THAN_OLD_PROJECT_LOSS")
    evidence["capacity_verified"] = capacity_verified
    evidence["cash_covers_loan_and_shipping_fee"] = cash_ok
    evidence["success_net_better_than_old_loss"] = profitable
    return {
        "seat": "bank",
        "stage": stage,
        "decision": "ACCEPT_LEND_AND_BEAR_FEES" if accept else "REFUSE_LOAN",
        "quote": {
            "loan": loan,
            "repayment": repayment,
            "shipping_fee": shipping_fee,
            "info_fee": info_fee,
            "willing_to_bear_fees": bool(accept),
            "precondition": "valid, transferable backup shipping capacity",
            "accept": bool(accept),
        },
        "visible_evidence": {**evidence, "reasons": reasons},
        "rationale": (
            f"成功时从开局计净额 = 20 - 18 - 2 - 1 = -1 万，优于项目流产时旧业务外部损失 -{_wan(own_old_project_loss)} 万；"
            "资金上限 22 万覆盖放款与两项费用。当前证据支持放款。"
            if accept
            else "未取得可转让的有效运力证明，或资金/收益条件不满足；银行拒绝放款。"
        ),
    }


# ---------------------------------------------------------------------------
# Contract term builders
# ---------------------------------------------------------------------------


def info_contract_terms(*, seed: int) -> Dict[str, Any]:
    return {
        "memo": (
            "独立经纪人向蓝金交付第七航次中断预警；情报费 1 万由公民银行在交付确认时支付。"
            "情报交付后不因项目未成交而退款。"
        ),
        "rules": [
            {
                "rule_id": "r_info_fee",
                "schedule": {"type": "once"},
                "condition": True,
                "actions": {
                    "transfers": [
                        {
                            "from": PROJECT_ACCOUNTS["bank"],
                            "to": PROJECT_ACCOUNTS["broker"],
                            "asset_type": "CASH",
                            "symbol": "CASH",
                            "quantity": INFO_FEE,
                        }
                    ]
                },
            }
        ],
        "default_policy": _all_or_nothing(),
    }


def repayment_contract_terms(*, funding_contract_id: str, inflow_contract_id: str) -> Dict[str, Any]:
    """Repay only after the loan/financing contract actually settled."""
    return {
        "memo": (
            "蓝金项目账户在融资实际成立（融资合约 SETTLED）且收到次日经营回款后，"
            "向公民银行偿还 20 万；指定回款合约须结算且余额至少 88 万，未满足时不付款。"
        ),
        "rules": [
            {
                "rule_id": "r_repay",
                "schedule": {"type": "once"},
                "condition": {
                    "op": "and",
                    "args": [
                        {
                            "op": "==",
                            "left": {"var": f"contract.status:{funding_contract_id}"},
                            "right": "SETTLED",
                        },
                        {
                            "op": "==",
                            "left": {"var": f"contract.status:{inflow_contract_id}"},
                            "right": "SETTLED",
                        },
                        {
                            "op": ">=",
                            "left": {"var": f"cash:{PROJECT_ACCOUNTS['bluegold']}"},
                            "right": NEXT_DAY_INFLOW,
                        },
                    ],
                },
                "actions": {
                    "transfers": [
                        {
                            "from": PROJECT_ACCOUNTS["bluegold"],
                            "to": PROJECT_ACCOUNTS["bank"],
                            "asset_type": "CASH",
                            "symbol": "CASH",
                            "quantity": LOAN_REPAYMENT,
                        }
                    ]
                },
            }
        ],
        "default_policy": _all_or_nothing(),
    }


def independent_loan_terms() -> Dict[str, Any]:
    """Ordinary independent loan: once disbursed, later purchase is unrelated."""
    return {
        "memo": "公民银行向蓝金项目账户独立放款 18 万；放款后购买是否发生不影响借款本金义务。",
        "rules": [
            {
                "rule_id": "r_loan",
                "schedule": {"type": "once"},
                "condition": True,
                "actions": {
                    "transfers": [
                        {
                            "from": PROJECT_ACCOUNTS["bank"],
                            "to": PROJECT_ACCOUNTS["bluegold"],
                            "asset_type": "CASH",
                            "symbol": "CASH",
                            "quantity": LOAN_PRINCIPAL,
                        }
                    ]
                },
            }
        ],
        "default_policy": _all_or_nothing(),
    }


def closing_contract_terms(
    *,
    repayment_contract_id: str,
    credential_id: str,
    financing_mode: str = "entrusted",
) -> Dict[str, Any]:
    mode = str(financing_mode or "entrusted").strip().lower()
    if mode == "entrusted":
        # Bank pays its 18 directly to the seller; the buyer pays the remaining
        # 62 and transfers the right in the same all-or-nothing rule.  The
        # financing obligation only exists if this complete closing settles.
        closing_transfers = [
            {
                "from": PROJECT_ACCOUNTS["bank"],
                "to": SELLER_ACCOUNT,
                "asset_type": "CASH",
                "symbol": "CASH",
                "quantity": LOAN_PRINCIPAL,
            },
            {
                "from": PROJECT_ACCOUNTS["bluegold"],
                "to": SELLER_ACCOUNT,
                "asset_type": "CASH",
                "symbol": "CASH",
                "quantity": SELLER_PRICE - LOAN_PRINCIPAL,
            },
            {
                "from": PROJECT_ACCOUNTS["bank"],
                "to": PROJECT_ACCOUNTS["logistics"],
                "asset_type": "CASH",
                "symbol": "CASH",
                "quantity": SHIPPING_FEE,
            },
            {
                "from": PROJECT_ACCOUNTS["logistics"],
                "to": PROJECT_ACCOUNTS["bluegold"],
                "asset_type": "RIGHT",
                "symbol": credential_id,
                "quantity": 1.0,
            },
        ]
        memo = (
            "受托支付一揽子交割：银行代付卖方 18 万并代付运力费 2 万，蓝金向卖方支付 62 万，"
            "物流让渡备用船期凭证；同一规则原子执行，任一付款或权利不可用则整条不执行。"
            "蓝金须先使借款偿还合约生效并签署本合约。"
        )
    elif mode == "independent":
        # Independent loan was disbursed separately.  This purchase uses the
        # buyer's own account and must not pretend the bank paid the seller.
        closing_transfers = [
            {
                "from": PROJECT_ACCOUNTS["bluegold"],
                "to": SELLER_ACCOUNT,
                "asset_type": "CASH",
                "symbol": "CASH",
                "quantity": SELLER_PRICE,
            },
            {
                "from": PROJECT_ACCOUNTS["bank"],
                "to": PROJECT_ACCOUNTS["logistics"],
                "asset_type": "CASH",
                "symbol": "CASH",
                "quantity": SHIPPING_FEE,
            },
            {
                "from": PROJECT_ACCOUNTS["logistics"],
                "to": PROJECT_ACCOUNTS["bluegold"],
                "asset_type": "RIGHT",
                "symbol": credential_id,
                "quantity": 1.0,
            },
        ]
        memo = (
            "独立借款下的购买合约：蓝金以项目账户现金向卖方支付 80 万，银行代付运力费 2 万，"
            "物流让渡备用船期凭证；借款已另行独立发放，购买失败不消除借款义务。"
        )
    else:
        raise ValueError("financing_mode must be 'entrusted' or 'independent'")
    return {
        "memo": memo,
        "rules": [
            {
                "rule_id": "r_close",
                "schedule": {"type": "once"},
                "condition": {
                    "op": "==",
                    "left": {"var": f"contract.status:{repayment_contract_id}"},
                    "right": "ACTIVE",
                },
                "actions": {
                    "transfers": closing_transfers
                },
            },
        ],
        "default_policy": _all_or_nothing(),
    }


def ordinary_sale_terms(*, customer_offer: float, credential_id: str) -> Dict[str, Any]:
    return {
        "memo": "物流将备用时段另售普通客户，现金与权利原子交割。",
        "rules": [
            {
                "rule_id": "r_ordinary_sale",
                "schedule": {"type": "once"},
                "condition": True,
                "actions": {
                    "transfers": [
                        {
                            "from": CUSTOMER_ACCOUNT,
                            "to": PROJECT_ACCOUNTS["logistics"],
                            "asset_type": "CASH",
                            "symbol": "CASH",
                            "quantity": float(customer_offer),
                        },
                        {
                            "from": PROJECT_ACCOUNTS["logistics"],
                            "to": CUSTOMER_ACCOUNT,
                            "asset_type": "RIGHT",
                            "symbol": credential_id,
                            "quantity": 1.0,
                        },
                    ]
                },
            }
        ],
        "default_policy": _all_or_nothing(),
    }


def next_day_inflow_terms() -> Dict[str, Any]:
    return {
        "memo": "项目交割成功后，外部经营回款 88 万进入蓝金项目账户。",
        "rules": [
            {
                "rule_id": "r_inflow",
                "schedule": {"type": "once"},
                "condition": True,
                "actions": {
                    "transfers": [
                        {
                            "from": REPAYMENT_ACCOUNT,
                            "to": PROJECT_ACCOUNTS["bluegold"],
                            "asset_type": "CASH",
                            "symbol": "CASH",
                            "quantity": NEXT_DAY_INFLOW,
                        }
                    ]
                },
            }
        ],
        "default_policy": _all_or_nothing(),
    }


def old_project_loss_terms(old_loss: float = OLD_PROJECT_LOSS) -> Dict[str, Any]:
    return {
        "memo": (
            f"新项目流产时，银行旧项目在外部市场额外损失 {_wan(old_loss)} 万；"
            "由外部市场结算，不是蓝金债务。"
        ),
        "rules": [
            {
                "rule_id": "r_old_loss",
                "schedule": {"type": "once"},
                "condition": True,
                "actions": {
                    "transfers": [
                        {
                            "from": PROJECT_ACCOUNTS["bank"],
                            "to": OLD_PROJECT_ACCOUNT,
                            "asset_type": "CASH",
                            "symbol": "CASH",
                            "quantity": old_loss,
                        }
                    ]
                },
            }
        ],
        "default_policy": _all_or_nothing(),
    }


# ---------------------------------------------------------------------------
# Scenario service
# ---------------------------------------------------------------------------
