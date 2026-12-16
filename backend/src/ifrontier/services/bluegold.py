"""Blue-gold playable scenario service (设计/10 §6 H, 设计/09 §2).

This module is deliberately a *narrow* scenario orchestrator: it does not add a
new ledger, right, news or contract engine.  Every economic move goes through
the existing ``rights``, ``ContractService`` and ``ledger`` paths; every public
or private message goes through ``NewsService``.

Branches are selected by host inputs:

* ``external_outcome``: ``"B"`` (original slot cancelled, backup slot remains
  usable) or ``"C"`` (both slots are withdrawn at day-2 12:00).
* ``customer_offer``: the ordinary customer's offer for the backup slot that
  logistics sees at day-2 12:00.  Default 10,000; raising it to 35,000 is the
  *single* input change that produces the B3 replay (logistics refuses to
  transfer, bank refuses to lend, project fails, bank's old-business loss of
  40,000 is settled externally).
* ``financing_mode``: ``"entrusted"`` (default; bank pays the seller 18 and
  freight fee 2, buyer pays 62 and transfers the right in one atomic closing
  rule) or ``"independent"`` (a separate loan contract disburses 18 to the
  buyer before a separate purchase; the loan can exist even if purchase fails).

B1 uses the fixed 09 table: loan 180,000 / repay 200,000, shipping fee 20,000,
information fee 10,000, seller price 800,000, next-day inflow 880,000; all
amounts are rounded to the scenario's fixed credit precision (2 decimals).

Deviation from 09 §2.4 that is made explicit here: the 10,000 information fee
is paid when the warning is delivered (day 1), not conditioned on closing.  This
is what lets branch C show "an already completed independent message trade is
kept, conditional fees are not charged".  B1's final balances are unchanged
(bluegold +6, bank -1, logistics +2, broker +1 万).

Branch B2 (bluegold pays the fees from next-day inflow) and branch D (bluegold
already exited) are not implemented by this service.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite.contracts import get_contract as get_contract_record
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from ifrontier.services import rights as rights_service
from ifrontier.services.contracts import ContractService
from ifrontier.services.game_time import economic_now, parse_time_utc
from ifrontier.services.news import NewsService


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


def _brief_text(role: str, *, seed: int, credential_id: str, customer_offer: float) -> str:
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
            f"放款前必须核验有效运力。旧项目已占用你行人员：若新项目流产，旧业务额外损失 {_wan(OLD_PROJECT_LOSS)} 万信用点，"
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


def fee_terms() -> Dict[str, float]:
    return {
        "loan": LOAN_PRINCIPAL,
        "repayment": LOAN_REPAYMENT,
        "shipping_fee": SHIPPING_FEE,
        "info_fee": INFO_FEE,
        "seller_price": SELLER_PRICE,
        "old_project_loss": OLD_PROJECT_LOSS,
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


def repayment_contract_terms(*, funding_contract_id: str) -> Dict[str, Any]:
    """Repay only after the loan/financing contract actually settled."""
    return {
        "memo": (
            "蓝金项目账户在融资实际成立（融资合约 SETTLED）且收到次日经营回款后，"
            "向公民银行偿还 20 万；融资未成立或回款未到时不产生付款。"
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


def old_project_loss_terms() -> Dict[str, Any]:
    return {
        "memo": (
            f"新项目流产时，银行旧项目在外部市场额外损失 {_wan(OLD_PROJECT_LOSS)} 万；"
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
                            "quantity": OLD_PROJECT_LOSS,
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


class BlueGoldScenarioService:
    """One blue-gold replay per room, persisted under ``game_meta``."""

    def __init__(self) -> None:
        self._event_store = SqliteEventStore()
        self._news = NewsService(self._event_store)
        self._contracts = ContractService(self._event_store)

    # -- persistence -------------------------------------------------------

    def _load_state(self) -> Optional[Dict[str, Any]]:
        row = get_connection().execute(
            "SELECT value FROM game_meta WHERE key = ?", (SCENARIO_KEY,)
        ).fetchone()
        if row is None:
            return None
        try:
            state = json.loads(row["value"])
        except (TypeError, ValueError):
            return None
        return state if isinstance(state, dict) else None

    def _save_state(self, state: Dict[str, Any]) -> None:
        conn = get_connection()
        payload = json.dumps(state, ensure_ascii=False)
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO game_meta(key, value) VALUES (?, ?)",
                (SCENARIO_KEY, payload),
            )

    def _require_state(self) -> Dict[str, Any]:
        state = self._load_state()
        if state is None:
            raise ValueError("no blue-gold scenario has been started in this room")
        return state

    # -- read views --------------------------------------------------------

    def get_state(self) -> Dict[str, Any]:
        """Admin/host view.  Contains host inputs and per-role histories."""
        return self._require_state()

    def get_public_chronicle(self) -> Dict[str, Any]:
        state = self._load_state()
        if state is None:
            return {"scenario_id": None, "entries": []}
        # Public output is strict: legacy/unmarked entries are not silently
        # promoted to public history.  Old records require explicit audit.
        entries = [
            dict(entry)
            for entry in state.get("chronicle", [])
            if entry.get("public") is True
        ]
        return {"scenario_id": state.get("scenario_id"), "entries": entries}

    # -- setup helpers -----------------------------------------------------

    @staticmethod
    def _account_rows() -> List[tuple[str, str, float]]:
        rows: List[tuple[str, str, float]] = []
        for account_id, cash in PROJECT_INITIAL.items():
            rows.append((account_id, "project", float(cash)))
        for account_id, cash in EXTERNAL_INITIAL.items():
            rows.append((account_id, "external", float(cash)))
        return rows

    def _ensure_accounts(self) -> None:
        for account_id, owner_type, cash in self._account_rows():
            try:
                existing = get_snapshot(account_id).cash
            except ValueError:
                existing = None
            if existing is not None and abs(float(existing) - cash) > 0.005:
                raise ValueError(
                    f"account {account_id} already exists with {existing} credits; "
                    f"blue-gold scenario requires {cash} in a fresh room"
                )
            create_account(account_id, owner_type=owner_type, initial_cash=cash)
        for actor in ACTORS.values():
            create_account(actor, owner_type="user", initial_cash=PERSONAL_INITIAL)
            news_db.create_user(actor)

    def _create_contract(
        self,
        *,
        title: str,
        terms: Dict[str, Any],
        parties: List[str],
        required_signers: List[str],
        creator: str,
        signers: Iterable[str],
        contract_id: Optional[str] = None,
    ) -> str:
        cid = str(contract_id) if contract_id else str(uuid.uuid4())
        existing = get_contract_record(cid)
        if existing is None:
            cid = self._contracts.create_contract(
                kind="RULES",
                title=title,
                terms=terms,
                parties=parties,
                required_signers=required_signers,
                actor_id=creator,
                trigger_policy=_policy(),
                contract_id=cid,
            )
        for signer in signers:
            current = get_contract_record(cid)
            if current is None:
                raise ValueError(f"contract {cid} disappeared during creation")
            if current.status not in {"DRAFT", "SIGNED"}:
                break
            if signer not in current.signed_parties:
                self._contracts.sign_contract(contract_id=cid, signer=signer)
        return cid

    def _create_and_run_external(
        self,
        *,
        title: str,
        terms: Dict[str, Any],
        parties: List[str],
        required_signers: List[str],
        creator: str,
        signers: Iterable[str],
        runner: str,
        contract_id: Optional[str] = None,
    ) -> str:
        cid = self._create_contract(
            title=title,
            terms=terms,
            parties=parties,
            required_signers=required_signers,
            creator=creator,
            signers=signers,
            contract_id=contract_id,
        )
        record = get_contract_record(cid)
        if record is None:
            raise ValueError(f"external contract {cid} is missing")
        if record.status in {"SETTLED", "DEFAULTED", "TERMINATED"}:
            return cid
        if record.status in {"DRAFT", "SIGNED"}:
            self._contracts.activate_contract(contract_id=cid, actor_id=runner)
            record = get_contract_record(cid)
        if record is not None and record.status == "ACTIVE":
            self._contracts.run_rules(contract_id=cid, actor_id=runner)
        return cid

    def _public_news(self, *, kind: str, text: str, actor_id: str, at: datetime, card_key: str, state: Dict[str, Any]) -> tuple[str, str]:
        card_id, _ = self._news.create_card(
            kind=kind,
            image_anchor_id=None,
            image_uri=None,
            truth_payload={
                "scenario_id": state["scenario_id"],
                "public": True,
                "card_key": card_key,
            },
            symbols=[],
            tags=["bluegold", card_key],
            actor_id=actor_id,
            now=at,
        )
        variant_id, _ = self._news.emit_variant(
            card_id=card_id,
            author_id=actor_id,
            text=text,
            now=at,
        )
        self._news.broadcast_variant(
            variant_id=variant_id,
            channel="public",
            visibility_level="PUBLIC",
            actor_id=actor_id,
            now=at,
        )
        state.setdefault("news", {})[f"{card_key}_card"] = card_id
        state["news"][f"{card_key}_variant"] = variant_id
        return card_id, variant_id

    def _private_news(
        self,
        *,
        kind: str,
        card_key: str,
        texts: Dict[str, str],
        actor_id: str,
        at: datetime,
        state: Dict[str, Any],
        delivery_reason: str,
    ) -> Dict[str, str]:
        card_id, _ = self._news.create_card(
            kind=kind,
            image_anchor_id=None,
            image_uri=None,
            truth_payload={
                "scenario_id": state["scenario_id"],
                "public": False,
                "card_key": card_key,
            },
            symbols=[],
            tags=["bluegold", card_key],
            actor_id=actor_id,
            now=at,
        )
        state.setdefault("news", {})[f"{card_key}_card"] = card_id
        variants: Dict[str, str] = {}
        for role, text in texts.items():
            variant_id, _ = self._news.emit_variant(
                card_id=card_id,
                author_id=actor_id,
                text=text,
                now=at,
            )
            self._news.deliver_variant(
                variant_id=variant_id,
                to_player_id=ACTORS[role],
                from_actor_id=actor_id,
                visibility_level="PRIVATE",
                delivery_reason=delivery_reason,
                now=at,
            )
            variants[role] = variant_id
        state["news"][f"{card_key}_variants"] = variants
        return variants

    @staticmethod
    def _chronicle(
        entry_list: List[Dict[str, Any]],
        *,
        at: datetime,
        kind: str,
        text: str,
        public: bool = False,
        **extra: Any,
    ) -> None:
        entry = {
            "seq": len(entry_list) + 1,
            "at": _iso(at),
            "kind": kind,
            "text": text,
            "public": bool(public),
        }
        entry.update({k: v for k, v in extra.items() if v is not None})
        entry_list.append(entry)

    @staticmethod
    def _last_contract_event_time(contract_id: Optional[str], fallback: datetime) -> datetime:
        if not contract_id:
            return fallback
        try:
            row = get_connection().execute(
                "SELECT occurred_at FROM events WHERE contract_id = ? ORDER BY rowid DESC LIMIT 1",
                (str(contract_id),),
            ).fetchone()
        except Exception:
            return fallback
        if row is None:
            return fallback
        try:
            return parse_time_utc(row["occurred_at"])
        except ValueError:
            return fallback

    @staticmethod
    def _contract_cash_received(contract_id: Optional[str], account_id: str) -> float:
        """Cash actually credited by rules of one contract (not current balance)."""
        if not contract_id:
            return 0.0
        try:
            conn = get_connection()
            rows = conn.execute(
                "SELECT payload_json FROM events WHERE contract_id = ? "
                "AND lower(event_type) LIKE '%rule_executed%'",
                (str(contract_id),),
            ).fetchall()
            settlement_ids = set()
            for row in rows:
                try:
                    payload = json.loads(row["payload_json"] or "{}")
                except Exception:
                    continue
                sid = payload.get("settlement_event_id")
                if sid:
                    settlement_ids.add(str(sid))
            if not settlement_ids:
                return 0.0
            marks = ",".join("?" for _ in settlement_ids)
            total = conn.execute(
                f"SELECT COALESCE(SUM(delta), 0) AS total FROM ledger_entries "
                f"WHERE account_id = ? AND asset_type = 'CASH' AND event_id IN ({marks})",
                (str(account_id), *sorted(settlement_ids)),
            ).fetchone()
            return float(total["total"] or 0.0)
        except Exception:
            return 0.0

    # -- start -------------------------------------------------------------

    def start(
        self,
        *,
        seed: int = SCENARIO_SEED,
        external_outcome: str = "B",
        customer_offer: float = DEFAULT_CUSTOMER_OFFER,
        financing_mode: str = "entrusted",
        now: datetime | str | None = None,
    ) -> Dict[str, Any]:
        seed_i = int(seed)
        outcome = str(external_outcome or "").strip().upper()
        if outcome not in {"B", "C"}:
            raise ValueError("external_outcome must be 'B' or 'C'")
        mode = str(financing_mode or "entrusted").strip().lower()
        if mode not in {"entrusted", "independent"}:
            raise ValueError("financing_mode must be 'entrusted' or 'independent'")
        offer = round(float(customer_offer), int(CURRENCY["precision"]))
        if offer < 0:
            raise ValueError("customer_offer must be >= 0")
        existing = self._load_state()
        if existing is not None:
            if (
                int(existing.get("seed", -1)) != seed_i
                or existing.get("inputs", {}).get("external_outcome") != outcome
                or abs(float(existing.get("inputs", {}).get("customer_offer", -1)) - offer) > 0.005
                or str(existing.get("financing_mode") or "entrusted") != mode
            ):
                raise ValueError(
                    "blue-gold scenario already started with different inputs; use a fresh room to replay"
                )
            return existing

        started_at = _now(now)
        times = scenario_times(started_at)
        scenario_id = f"bluegold-{seed_i}"
        credential_id = slot_credential_id(seed_i)
        subject_id = slot_subject_id(seed_i)

        self._ensure_accounts()

        # 1) Verifiable backup shipping-slot right, deadline = day-2 16:00.
        right_receipt = rights_service.issue_credential(
            credential_id=credential_id,
            kind=KIND_SHIPPING_SLOT,
            issuer_id=ISSUER_ID,
            holder_id=SLOT_HOLDER,
            subject_id=subject_id,
            event_id=f"bg:{seed_i}:right:issue",
            expires_at=times["deadline"],
            actor_id=ISSUER_ID,
            metadata={
                "scenario_id": scenario_id,
                "voyage": "voyage-7",
                "slot": "backup",
                "deadline": _iso(times["deadline"]),
                "issued_at": _iso(started_at),
            },
            now=started_at,
        )

        state: Dict[str, Any] = {
            "scenario_id": scenario_id,
            "version": SCENARIO_VERSION,
            "seed": seed_i,
            "currency": dict(CURRENCY),
            "financing_mode": mode,
            "inputs": {
                "external_outcome": outcome,
                "customer_offer": float(offer),
                "fee_payer": "BANK",
            },
            "phase": "started",
            "times": {key: _iso(value) for key, value in times.items()},
            "initial_balances": {
                account_id: float(get_snapshot(account_id).cash)
                for account_id in (*PROJECT_INITIAL, *EXTERNAL_INITIAL, *ACTORS.values())
            },
            "right": {
                "credential_id": credential_id,
                "kind": KIND_SHIPPING_SLOT,
                "issuer_id": ISSUER_ID,
                "holder_id": SLOT_HOLDER,
                "subject_id": subject_id,
                "expires_at": _iso(times["deadline"]),
                "issued_event_id": right_receipt.get("event_id"),
            },
            "news": {},
            "contracts": {},
            "decisions": {"start": {}, "resolve": {}},
            "external": {},
            "outcome": {},
            "chronicle": [],
            "personal_history": {},
        }

        # 2) Public tender + four private seat briefs + broker's private warning.
        tender_card, tender_variant = self._public_news(
            kind="MAJOR_EVENT",
            text=TENDER_TEXT,
            actor_id=ACTORS["bluegold"],
            at=started_at,
            card_key="tender",
            state=state,
        )
        brief_variants = self._private_news(
            kind="RUMOR",
            card_key="brief",
            texts={
                role: _brief_text(
                    role,
                    seed=seed_i,
                    credential_id=credential_id,
                    customer_offer=DEFAULT_CUSTOMER_OFFER,
                )
                for role in ROLES
            },
            actor_id="system",
            at=started_at,
            state=state,
            delivery_reason="SCENARIO_BRIEF",
        )
        # The warning is the broker's own private delivery to bluegold only; the
        # broker's seat brief above stays the broker's own inbox item.
        warning_card, _ = self._news.create_card(
            kind="OMEN",
            image_anchor_id=None,
            image_uri=None,
            truth_payload={
                "scenario_id": scenario_id,
                "public": False,
                "card_key": "warning",
            },
            symbols=[],
            tags=["bluegold", "warning"],
            actor_id=ACTORS["broker"],
            now=started_at,
        )
        warning_variant, _ = self._news.emit_variant(
            card_id=warning_card,
            author_id=ACTORS["broker"],
            text=_warning_text(seed_i),
            now=started_at,
        )
        self._news.deliver_variant(
            variant_id=warning_variant,
            to_player_id=ACTORS["bluegold"],
            from_actor_id=ACTORS["broker"],
            visibility_level="PRIVATE",
            delivery_reason="BROKER_TIP",
            now=started_at,
        )
        state["news"]["warning_card"] = warning_card
        state["news"]["warning_variant"] = warning_variant

        # 3) NPC decisions at day-1 (same initial state for B1, B3 and C) and
        #    the broker's real information-sale contract, pre-signed by broker
        #    and bank.  The player must sign with their own session.
        broker_cash = float(get_snapshot(PROJECT_ACCOUNTS["broker"]).cash)
        broker_dec = broker_decision(
            seed=seed_i,
            warning_visible=True,
            public_fee_offer=INFO_FEE,
            own_cash=broker_cash,
        )
        info_contract_id = self._create_contract(
            title="第七航次预警情报交易（独立经纪人 / 蓝金 / 公民银行）",
            terms=info_contract_terms(seed=seed_i),
            parties=[ACTORS["broker"], ACTORS["bluegold"], ACTORS["bank"]],
            required_signers=[ACTORS["broker"], ACTORS["bluegold"], ACTORS["bank"]],
            creator=ACTORS["broker"],
            signers=[ACTORS["broker"], ACTORS["bank"]],
            contract_id=scenario_contract_id(seed_i, "info"),
        )
        broker_dec["contract_id"] = info_contract_id
        broker_dec["visible_evidence"]["own_project_cash"] = broker_cash
        state["contracts"]["info"] = info_contract_id
        state["decisions"]["start"]["broker"] = broker_dec

        right_view = rights_service.get_credential(
            credential_id, viewer_id=SLOT_HOLDER, at=started_at
        ) or {}
        start_logistics = logistics_decision(
            stage="start",
            right_visible=bool(right_view.get("valid")),
            right_status=str(right_view.get("status") or "UNKNOWN"),
            shipping_fee_offer=SHIPPING_FEE,
            customer_offer=DEFAULT_CUSTOMER_OFFER,
        )
        start_logistics["visible_evidence"]["right_expires_at"] = right_view.get("expires_at")
        start_bank = bank_decision(
            stage="start",
            own_cash=float(get_snapshot(PROJECT_ACCOUNTS["bank"]).cash),
            own_old_project_loss=OLD_PROJECT_LOSS,
            initial_cash=PROJECT_INITIAL[PROJECT_ACCOUNTS["bank"]],
            fees=fee_terms(),
            info_fee_paid=False,
            logistics_decision_view=None,
            right_verification=None,
        )
        # The bank pre-signs the info contract (due-diligence fee) as part of its
        # day-1 quote; this is recorded as its own decision, not hidden truth.
        start_bank["visible_evidence"]["info_contract_presigned"] = True
        start_bank["visible_evidence"]["info_contract_id"] = info_contract_id
        state["decisions"]["start"]["logistics"] = start_logistics
        state["decisions"]["start"]["bank"] = start_bank

        self._chronicle(
            state["chronicle"],
            at=started_at,
            kind="tender",
            text="蓝金矿业公开征集矿权竞购的融资与运力方案，截止第二天 16 时。",
            news_card_id=tender_card,
            news_variant_id=tender_variant,
            public=True,
        )

        self._save_state(state)
        return state

    # -- resolve external world state (day-2 12:00) ------------------------

    def resolve_external(self, *, now: datetime | str | None = None) -> Dict[str, Any]:
        state = self._require_state()
        if state.get("phase") in {"resolved", "finalized"}:
            return state
        now_dt = _now(now)
        times = {key: parse_time_utc(value) for key, value in state["times"].items()}
        if now_dt < times["external_at"]:
            raise ValueError(
                "external state is not due yet: " + _iso(times["external_at"])
            )

        seed = int(state["seed"])
        credential_id = state["right"]["credential_id"]
        subject_id = state["right"]["subject_id"]
        outcome = state["inputs"]["external_outcome"]
        customer_offer = float(state["inputs"]["customer_offer"])

        # External facts first: receipts to those entitled, public notice only
        # for public facts.
        receipts = _resolve_receipts(outcome, customer_offer=customer_offer)
        self._private_news(
            kind="MAJOR_EVENT",
            card_key="receipts",
            texts={role: receipts[role] for role in ("bluegold", "bank", "logistics")},
            actor_id="external:carrier",
            at=now_dt,
            state=state,
            delivery_reason="EXTERNAL_RECEIPT",
        )
        notice_card, notice_variant = self._public_news(
            kind="MAJOR_EVENT",
            text=receipts["public"],
            actor_id="external:carrier",
            at=now_dt,
            card_key="notice",
            state=state,
        )
        self._chronicle(
            state["chronicle"],
            at=now_dt,
            kind="external_notice",
            text=receipts["public"],
            news_card_id=notice_card,
            news_variant_id=notice_variant,
            public=True,
        )

        right_before = rights_service.get_credential(
            credential_id, viewer_id=ISSUER_ID, at=now_dt
        ) or {}
        external: Dict[str, Any] = {
            "outcome": outcome,
            "resolved_at": _iso(now_dt),
            "original_slot": "CANCELLED",
            "customer_offer": float(customer_offer),
        }
        right_verification: Dict[str, Any] = {"valid": False, "reason": "UNKNOWN"}

        if outcome == "C":
            external["backup_slot"] = "CANCELLED"
            if str(right_before.get("status")) in {"ACTIVE", "LOCKED"}:
                rights_service.cancel_credential(
                    credential_id=credential_id,
                    actor_id=ISSUER_ID,
                    expected_version=int(right_before["version"]),
                    event_id=f"bg:{seed}:right:cancel",
                    now=now_dt,
                )
            right_verification = rights_service.verify_credential(
                credential_id,
                holder_id=SLOT_HOLDER,
                subject_id=subject_id,
                at=now_dt,
            )
            logistics_dec = logistics_decision(
                stage="resolve",
                right_visible=False,
                right_status="CANCELLED",
                shipping_fee_offer=SHIPPING_FEE,
                customer_offer=None,
            )
            bank_dec = bank_decision(
                stage="resolve",
                own_cash=float(get_snapshot(PROJECT_ACCOUNTS["bank"]).cash),
                own_old_project_loss=OLD_PROJECT_LOSS,
                initial_cash=PROJECT_INITIAL[PROJECT_ACCOUNTS["bank"]],
                fees=fee_terms(),
                info_fee_paid=self._contract_status(state["contracts"].get("info")) == "SETTLED",
                logistics_decision_view=logistics_dec,
                right_verification=right_verification,
            )
            state["external"] = external
            state["decisions"]["resolve"]["logistics"] = logistics_dec
            state["decisions"]["resolve"]["bank"] = bank_dec
            state["decisions"]["resolve"]["broker"] = {
                "seat": "broker",
                "stage": "resolve",
                "decision": "INFO_ALREADY_DELIVERED",
                "visible_evidence": {"warning_delivered": True},
                "rationale": "情报已交付；后续风险由各席位自行判断。",
            }
            # Player-facing quote result (no counterparty private numbers).
            self._private_news(
                kind="ANALYST_REPORT",
                card_key="quote_result",
                texts={
                    "bluegold": (
                        "【报价结果·仅蓝金】港区全线暂停，备用时段作废；"
                        "银行当前政策不放行新项目融资。当前没有可交割的备用运力，未生成借款或交割合约。"
                    )
                },
                actor_id="system",
                at=now_dt,
                state=state,
                delivery_reason="NPC_QUOTE_RESULT",
            )
            state["phase"] = "resolved"
            self._save_state(state)
            return state

        # outcome == "B": original slot cancelled, backup still registered.
        external["backup_slot"] = "AVAILABLE"
        right_verification = rights_service.verify_credential(
            credential_id,
            holder_id=SLOT_HOLDER,
            subject_id=subject_id,
            at=now_dt,
        )
        logistics_dec = logistics_decision(
            stage="resolve",
            right_visible=bool(right_verification.get("valid")),
            right_status=str(right_before.get("status") or "UNKNOWN"),
            shipping_fee_offer=SHIPPING_FEE,
            customer_offer=customer_offer,
        )
        logistics_dec["visible_evidence"]["right_verification"] = {
            "valid": bool(right_verification.get("valid")),
            "reason": right_verification.get("reason"),
        }
        bank_dec = bank_decision(
            stage="resolve",
            own_cash=float(get_snapshot(PROJECT_ACCOUNTS["bank"]).cash),
            own_old_project_loss=OLD_PROJECT_LOSS,
            initial_cash=PROJECT_INITIAL[PROJECT_ACCOUNTS["bank"]],
            fees=fee_terms(),
            info_fee_paid=self._contract_status(state["contracts"].get("info")) == "SETTLED",
            logistics_decision_view=logistics_dec,
            right_verification=right_verification,
        )
        state["external"] = external
        state["decisions"]["resolve"]["logistics"] = logistics_dec
        state["decisions"]["resolve"]["bank"] = bank_dec
        state["decisions"]["resolve"]["broker"] = {
            "seat": "broker",
            "stage": "resolve",
            "decision": "INFO_ALREADY_DELIVERED",
            "visible_evidence": {"warning_delivered": True},
            "rationale": "情报已交付；后续风险由各席位自行判断。",
        }

        if logistics_dec["decision"] == "ACCEPT_TRANSFER" and bank_dec["decision"] == "ACCEPT_LEND_AND_BEAR_FEES":
            # Bank-created repayment contract + logistics-created closing
            # contract.  NPCs pre-sign; the player signs with their own session.
            mode = str(state.get("financing_mode") or "entrusted")
            repayment_id = scenario_contract_id(seed, "repayment")
            closing_id = scenario_contract_id(seed, "closing")
            loan_id: Optional[str] = None
            funding_contract_id = closing_id
            if mode == "independent":
                loan_id = scenario_contract_id(seed, "loan")
                funding_contract_id = loan_id
                self._create_contract(
                    title="独立借款放款（公民银行 / 蓝金）",
                    terms=independent_loan_terms(),
                    parties=[ACTORS["bank"], ACTORS["bluegold"]],
                    required_signers=[ACTORS["bank"], ACTORS["bluegold"]],
                    creator=ACTORS["bank"],
                    signers=[ACTORS["bank"]],
                    contract_id=loan_id,
                )
            repayment_id = self._create_contract(
                title="项目借款次日偿还（公民银行 / 蓝金）",
                terms=repayment_contract_terms(funding_contract_id=funding_contract_id),
                parties=[ACTORS["bank"], ACTORS["bluegold"]],
                required_signers=[ACTORS["bank"], ACTORS["bluegold"]],
                creator=ACTORS["bank"],
                signers=[ACTORS["bank"]],
                contract_id=repayment_id,
            )
            closing_id = self._create_contract(
                title="蓝金矿权一揽子交割（备用船期、运力费、借款与卖方价款）",
                terms=closing_contract_terms(
                    repayment_contract_id=repayment_id,
                    credential_id=credential_id,
                    financing_mode=mode,
                ),
                parties=[
                    ACTORS["logistics"],
                    ACTORS["bluegold"],
                    ACTORS["bank"],
                    SELLER_ACCOUNT,
                ],
                required_signers=[
                    ACTORS["logistics"],
                    ACTORS["bluegold"],
                    ACTORS["bank"],
                    SELLER_ACCOUNT,
                ],
                creator=ACTORS["logistics"],
                signers=[ACTORS["logistics"], ACTORS["bank"], SELLER_ACCOUNT],
                contract_id=closing_id,
            )
            state["contracts"]["repayment"] = repayment_id
            state["contracts"]["closing"] = closing_id
            if loan_id:
                state["contracts"]["loan"] = loan_id
            if mode == "independent":
                quote_text = (
                    f"【报价结果·仅蓝金】{offer_marker(seed)}：物流同意以 2 万运力费让渡备用时段；"
                    "银行核验后同意独立放款 18 万并承担运力费。"
                    f"待签合约：独立借款合约 {loan_id}（请先签署、激活并提取）、"
                    f"借款偿还合约 {repayment_id}（请签署并激活）、"
                    f"购买/交割合约 {closing_id}（请签署并激活后触发）。"
                )
            else:
                quote_text = (
                    f"【报价结果·仅蓝金】{offer_marker(seed)}：物流同意以 2 万运力费让渡备用时段；"
                    "银行核验后同意受托代付卖方 18 万并承担运力费。"
                    f"待签合约：借款偿还合约 {repayment_id}（请先签署并激活）、"
                    f"一揽子交割合约 {closing_id}（请随后签署并激活）。"
                )
            self._private_news(
                kind="ANALYST_REPORT",
                card_key="quote_result",
                texts={
                    "bluegold": quote_text
                },
                actor_id="system",
                at=now_dt,
                state=state,
                delivery_reason="NPC_QUOTE_RESULT",
            )
        elif logistics_dec["decision"] == "REFUSE_AND_SELL_EXTERNAL" or (
            logistics_dec["decision"] == "ACCEPT_TRANSFER"
            and bank_dec["decision"] != "ACCEPT_LEND_AND_BEAR_FEES"
        ):
            # Logistics sells to the ordinary customer; cash and the right move
            # together.  No loan or closing contract is created for bluegold.
            if float(customer_offer) > 0 and bool(right_verification.get("valid")):
                sale_id = self._create_and_run_external(
                    title="备用时段另售普通客户（轨道物流 / 外部客户）",
                    terms=ordinary_sale_terms(
                        customer_offer=float(customer_offer), credential_id=credential_id
                    ),
                    parties=[ACTORS["logistics"], CUSTOMER_ACCOUNT],
                    required_signers=[ACTORS["logistics"], CUSTOMER_ACCOUNT],
                    creator=ACTORS["logistics"],
                    signers=[ACTORS["logistics"], CUSTOMER_ACCOUNT],
                    runner=CUSTOMER_ACCOUNT,
                    contract_id=scenario_contract_id(seed, "ordinary_sale"),
                )
                state["contracts"]["ordinary_sale"] = sale_id
                state["external"]["ordinary_sale"] = {
                    "contract_id": sale_id,
                    "price": float(customer_offer),
                    "buyer": CUSTOMER_ACCOUNT,
                }
            self._private_news(
                kind="ANALYST_REPORT",
                card_key="quote_result",
                texts={
                    "bluegold": (
                        "【报价结果·仅蓝金】物流拒绝按 2 万运力费让渡备用时段；"
                        "银行未出具借款合约。当前没有可交割的备用运力，未生成借款或交割合约。"
                    )
                },
                actor_id="system",
                at=now_dt,
                state=state,
                delivery_reason="NPC_QUOTE_RESULT",
            )
        else:
            # Right unavailable / capacity not verifiable: no closing.
            self._private_news(
                kind="ANALYST_REPORT",
                card_key="quote_result",
                texts={
                    "bluegold": (
                        "【报价结果·仅蓝金】当前没有可核验、可转让的备用运力；"
                        "银行未出具借款合约，未生成借款或交割合约。"
                    )
                },
                actor_id="system",
                at=now_dt,
                state=state,
                delivery_reason="NPC_QUOTE_RESULT",
            )

        state["phase"] = "resolved"
        self._save_state(state)
        return state

    def _contract_status(self, contract_id: Optional[str]) -> Optional[str]:
        if not contract_id:
            return None
        record = get_contract_record(str(contract_id))
        return str(record.status) if record is not None else None

    # -- next day settlement, world history and personal reviews -----------

    def next_day(self, *, now: datetime | str | None = None) -> Dict[str, Any]:
        state = self._require_state()
        if state.get("phase") == "finalized":
            return state
        if state.get("phase") != "resolved":
            raise ValueError("resolve the external state before settling the next day")
        now_dt = _now(now)
        times = {key: parse_time_utc(value) for key, value in state["times"].items()}
        if now_dt < times["next_day_at"]:
            raise ValueError(
                "the next-day settlement time has not arrived yet: "
                + _iso(times["next_day_at"])
            )

        contracts = state.get("contracts", {})
        steps = state.setdefault("steps", {})
        closing_id = contracts.get("closing")
        repayment_id = contracts.get("repayment")
        closing_status = self._contract_status(closing_id)
        seller_received = self._contract_cash_received(closing_id, SELLER_ACCOUNT)
        succeeded = bool(
            closing_id
            and closing_status == "SETTLED"
            and seller_received + 1e-6 >= SELLER_PRICE
        )

        outcome: Dict[str, Any] = {
            "project_succeeded": succeeded,
            "branch": state["inputs"]["external_outcome"],
            "customer_offer": float(state["inputs"]["customer_offer"]),
            "seller_received": seller_received,
        }

        if succeeded:
            # 1) External next-day operating inflow (real contract + ledger).
            inflow_id = contracts.get("next_day_inflow") or steps.get("next_day_inflow")
            if not inflow_id:
                inflow_id = scenario_contract_id(state["seed"], "next_day_inflow")
                steps["next_day_inflow"] = inflow_id
                self._save_state(state)
            # Stable step identity is persisted before any external transfer;
            # retries resume the same contract/receipt instead of paying twice.
            inflow_id = self._create_and_run_external(
                title="次日经营回款（外部结算）",
                terms=next_day_inflow_terms(),
                parties=[REPAYMENT_ACCOUNT, ACTORS["bluegold"]],
                required_signers=[REPAYMENT_ACCOUNT],
                creator=REPAYMENT_ACCOUNT,
                signers=[REPAYMENT_ACCOUNT],
                runner=REPAYMENT_ACCOUNT,
                contract_id=inflow_id,
            )
            contracts["next_day_inflow"] = inflow_id
            state["contracts"] = contracts
            self._save_state(state)

            # 2) The conditional repayment obligation becomes due now.  The
            #    contract was signed by the player before closing; the host
            #    settles it as the bank (any party may trigger).
            if repayment_id and self._contract_status(repayment_id) == "ACTIVE":
                self._contracts.run_rules(contract_id=repayment_id, actor_id=ACTORS["bank"])
            repayment_status = self._contract_status(repayment_id)
            outcome.update(
                {
                    "seller_paid": SELLER_PRICE,
                    "next_day_inflow": NEXT_DAY_INFLOW,
                    "next_day_inflow_contract_id": inflow_id,
                    "loan_repaid": (
                        LOAN_REPAYMENT if repayment_status == "SETTLED" else 0.0
                    ),
                    "repayment_contract_status": repayment_status,
                }
            )
            fact_time = self._last_contract_event_time(closing_id, times["deadline"])
            result_card, result_variant = self._public_news(
                kind="MAJOR_EVENT",
                text=PUBLIC_RESULT_SUCCESS,
                actor_id="system",
                at=fact_time,
                card_key="result",
                state=state,
            )
            self._chronicle(
                state["chronicle"],
                at=fact_time,
                kind="closing",
                text=PUBLIC_RESULT_SUCCESS,
                news_card_id=result_card,
                news_variant_id=result_variant,
                public=True,
            )
            self._chronicle(
                state["chronicle"],
                at=now_dt,
                kind="next_day",
                text=PUBLIC_NEXT_DAY_SUCCESS,
                public=True,
            )
        else:
            # Project failed: settle the bank's old-business loss externally
            # (never as bluegold's debt), and terminate active but unexecuted
            # conditional obligations.  Unsigned intents stay as history.
            old_loss_id = contracts.get("old_project_loss") or steps.get("old_project_loss")
            if not old_loss_id:
                old_loss_id = scenario_contract_id(state["seed"], "old_project_loss")
                steps["old_project_loss"] = old_loss_id
                self._save_state(state)
            old_loss_id = self._create_and_run_external(
                title="旧项目外部损失结算（公民银行）",
                terms=old_project_loss_terms(),
                parties=[ACTORS["bank"], OLD_PROJECT_ACCOUNT],
                required_signers=[ACTORS["bank"], OLD_PROJECT_ACCOUNT],
                creator=OLD_PROJECT_ACCOUNT,
                signers=[ACTORS["bank"], OLD_PROJECT_ACCOUNT],
                runner=OLD_PROJECT_ACCOUNT,
                contract_id=old_loss_id,
            )
            contracts["old_project_loss"] = old_loss_id
            state["contracts"] = contracts
            self._save_state(state)
            old_loss_status = self._contract_status(old_loss_id)
            terminated: List[str] = []
            for key in ("closing", "repayment"):
                cid = contracts.get(key)
                if cid and self._contract_status(cid) in {"ACTIVE", "SIGNED"}:
                    self._contracts.terminate_contract(
                        contract_id=cid,
                        actor_id=ACTORS["bank"],
                        reason="condition not met: project did not close",
                    )
                    terminated.append(cid)
            outcome.update(
                {
                    "seller_paid": 0.0,
                    "old_project_loss_contract_id": old_loss_id,
                    "old_project_loss_paid": old_loss_status == "SETTLED",
                    "terminated_contracts": terminated,
                    "repayment_contract_status": self._contract_status(repayment_id),
                    "closing_contract_status": self._contract_status(closing_id),
                }
            )
            if state["inputs"]["external_outcome"] == "C":
                failure_text = PUBLIC_RESULT_FAILURE_C
            else:
                failure_text = PUBLIC_RESULT_FAILURE_B
            defaulted_closing = closing_status == "DEFAULTED"
            fact_time = (
                self._last_contract_event_time(closing_id, times["deadline"])
                if defaulted_closing
                else times["deadline"]
            )
            result_card, result_variant = self._public_news(
                kind="MAJOR_EVENT",
                text=failure_text,
                actor_id="system",
                at=fact_time,
                card_key="result",
                state=state,
            )
            self._chronicle(
                state["chronicle"],
                at=fact_time,
                kind="closing",
                text=failure_text,
                news_card_id=result_card,
                news_variant_id=result_variant,
                public=True,
            )
            self._chronicle(
                state["chronicle"],
                at=now_dt,
                kind="next_day",
                text=PUBLIC_NEXT_DAY_FAILURE,
                public=True,
            )

        outcome["finalized_at"] = _iso(now_dt)
        state["outcome"] = outcome

        # 3) Private reviews / personal histories, only role-visible facts.
        reviews, histories = self._build_personal_history(state, outcome, now_dt)
        review_variants = self._private_news(
            kind="ANALYST_REPORT",
            card_key="review",
            texts=reviews,
            actor_id="system",
            at=now_dt,
            state=state,
            delivery_reason="PERSONAL_REVIEW",
        )
        for role in ROLES:
            histories[role]["review_variant_id"] = review_variants.get(role)
        state["personal_history"] = histories
        state["phase"] = "finalized"
        self._save_state(state)
        return state

    # -- personal histories / reviews --------------------------------------

    def _build_personal_history(
        self, state: Dict[str, Any], outcome: Dict[str, Any], now_dt: datetime
    ) -> tuple[Dict[str, str], Dict[str, Dict[str, Any]]]:
        initial = state.get("initial_balances", {})
        contracts = state.get("contracts", {})
        info_id = contracts.get("info")
        closing_id = contracts.get("closing")
        repayment_id = contracts.get("repayment")
        sale_id = contracts.get("ordinary_sale")
        inflow_id = contracts.get("next_day_inflow")
        old_loss_id = contracts.get("old_project_loss")
        info_status = self._contract_status(info_id)
        closing_status = self._contract_status(closing_id)
        repayment_status = self._contract_status(repayment_id)
        sale_status = self._contract_status(sale_id)
        inflow_status = self._contract_status(inflow_id)
        old_loss_status = self._contract_status(old_loss_id)
        old_loss_received = (
            self._contract_cash_received(old_loss_id, OLD_PROJECT_ACCOUNT)
            if old_loss_id
            else 0.0
        )
        succeeded = bool(outcome.get("project_succeeded"))
        branch = state["inputs"]["external_outcome"]
        customer_offer = float(state["inputs"]["customer_offer"])
        decisions = state.get("decisions", {})
        log_resolve = (decisions.get("resolve") or {}).get("logistics") or {}
        bank_resolve = (decisions.get("resolve") or {}).get("bank") or {}
        warning_delivered = bool(state.get("news", {}).get("warning_variant"))
        info_paid = info_status == "SETTLED"

        def final(account_id: str) -> float:
            return float(get_snapshot(account_id).cash)

        def delta(account_id: str) -> float:
            return final(account_id) - float(initial.get(account_id, final(account_id)))

        def signed_entries(role_actor: str, keys: Iterable[str]) -> List[Dict[str, Any]]:
            out: List[Dict[str, Any]] = []
            for key in keys:
                cid = contracts.get(key)
                if not cid:
                    continue
                record = get_contract_record(str(cid))
                if record is None:
                    continue
                if role_actor in {str(x).lower() for x in record.signed_parties}:
                    out.append(
                        {
                            "contract": key,
                            "contract_id": cid,
                            "title": record.title,
                            "status": record.status,
                        }
                    )
            return out

        def contract_entry(role_actor: str, key: str) -> Optional[Dict[str, Any]]:
            cid = contracts.get(key)
            if not cid:
                return None
            record = get_contract_record(str(cid))
            if record is None:
                return None
            return {
                "contract": key,
                "contract_id": cid,
                "title": record.title,
                "status": record.status,
                "signed": role_actor in {str(x).lower() for x in record.signed_parties},
            }

        bg_final = final(PROJECT_ACCOUNTS["bluegold"])
        bg_delta = delta(PROJECT_ACCOUNTS["bluegold"])
        bank_final = final(PROJECT_ACCOUNTS["bank"])
        bank_delta = delta(PROJECT_ACCOUNTS["bank"])
        log_final = final(PROJECT_ACCOUNTS["logistics"])
        log_delta = delta(PROJECT_ACCOUNTS["logistics"])
        broker_final = final(PROJECT_ACCOUNTS["broker"])
        broker_delta = delta(PROJECT_ACCOUNTS["broker"])

        # ---- bluegold ----
        bg_refused: List[str] = []
        if succeeded:
            bg_review = (
                "【蓝金私人复盘】你方项目账户开局 62 万信用点。你依据公开招标与独立经纪人的"
                "第七航次中断预警，签署了情报、借款偿还与一揽子交割合约，并按约触发交割："
                "银行放款 18 万并代付运力费 2 万、情报费 1 万；卖方收到 80 万；次日经营回款 88 万，"
                "其中 20 万按约偿还银行。"
                f"项目账户最终 {_wan(bg_final)} 万（较开局 {_wan(bg_delta)} 万）。"
            )
        elif closing_status == "DEFAULTED":
            bg_refused.append("交割违约：未发生放款、运力费或卖方付款")
            bg_review = (
                "【蓝金私人复盘】你方项目账户开局 62 万信用点。你签署了情报、借款偿还与一揽子交割合约，"
                "但在交割时备用船期已失效或资金不足，一揽子交割违约，未发生放款、运力费或卖方付款；"
                "项目未成交。"
                f"项目账户最终 {_wan(bg_final)} 万（较开局 {_wan(bg_delta)} 万）。"
            )
        else:
            if branch == "C":
                bg_refused.append("港区全线暂停，未取得备用船期")
                reason = "港区全线暂停，两个时段均停用"
            elif log_resolve.get("decision") == "REFUSE_AND_SELL_EXTERNAL" or bank_resolve.get("decision") == "REFUSE_LOAN":
                bg_refused.append("未取得可交割的备用运力，未签署借款或交割合约")
                reason = "物流拒绝让渡备用时段，银行未出具借款合约"
            else:
                bg_refused.append("未在截止前签齐并激活借款与交割合约")
                reason = "你未在截止前签齐并激活借款与交割合约"
            bg_review = (
                "【蓝金私人复盘】你方项目账户开局 62 万信用点。你依据公开招标与独立经纪人的预警，"
                f"签署了情报合约（情报费 1 万由银行支付）。{reason}；你未取得备用船期，项目未成交。"
                f"项目账户最终 {_wan(bg_final)} 万（较开局 {_wan(bg_delta)} 万）。"
            )
        bg_knows = [
            {"fact": "own_project_cash=62万; seller_price=80万; next_day_inflow=88万", "source": "private_brief"},
            {"fact": "public_tender_terms=18/20/2/1万", "source": "public_tender"},
        ]
        if warning_delivered:
            bg_knows.append(
                {
                    "fact": "original_slot_may_be_cancelled; backup_registered_to_logistics; bank_has_unspecified_exposure",
                    "source": "private_broker_warning",
                }
            )
        if branch == "C":
            bg_knows.append({"fact": "both_slots_withdrawn", "source": "external_receipt"})
        elif branch == "B":
            bg_knows.append({"fact": "original_cancelled_backup_registered", "source": "external_receipt"})
        bg_history = {
            "role": "bluegold",
            "knows": bg_knows,
            "signed": signed_entries(ACTORS["bluegold"], ("info", "repayment", "closing")),
            "refused": bg_refused,
            "contracts": [
                entry
                for entry in (
                    contract_entry(ACTORS["bluegold"], "info"),
                    contract_entry(ACTORS["bluegold"], "repayment"),
                    contract_entry(ACTORS["bluegold"], "closing"),
                )
                if entry
            ],
            "outcome": {
                "project_succeeded": succeeded,
                "cash_delta": bg_delta,
                "final_project_cash": bg_final,
            },
            "review_text": bg_review,
        }

        # ---- bank ----
        bank_refused: List[str] = []
        if old_loss_received > 0:
            old_loss_sentence = (
                f"旧项目外部损失 {_wan(old_loss_received)} 万由外部市场结算，不计入蓝金债务。"
            )
        else:
            old_loss_sentence = "旧项目外部损失未从项目账户支付，不计入蓝金债务。"
        if succeeded:
            bank_review = (
                "【公民银行私人复盘】你方项目账户开局 22 万信用点。你先支付情报费 1 万；"
                "核验备用船期有效且物流同意让渡后，放款 18 万并代付运力费 2 万；次日收回 20 万。"
                f"本次资金净流出 {_wan(-bank_delta)} 万（较开局 {_wan(bank_delta)} 万）。"
                f"你避免了旧项目可能承担的 {_wan(OLD_PROJECT_LOSS)} 万损失。"
            )
        else:
            if closing_status == "DEFAULTED":
                bank_refused.append("交割违约：未放款、未支付运力费")
                bank_review = (
                    "【公民银行私人复盘】你方项目账户开局 22 万信用点。你支付情报费 1 万；"
                    "一揽子交割违约（备用船期失效或资金不足），你未放款、未支付运力费。"
                    + old_loss_sentence
                    + f"项目账户最终 {_wan(bank_final)} 万（较开局 {_wan(bank_delta)} 万）。"
                )
            elif bank_resolve.get("decision") == "REFUSE_LOAN":
                bank_refused.append("拒绝放款：未取得可转让的有效运力证明")
                reason = (
                    "港区全线暂停，两个时段均停用" if branch == "C" else "物流拒绝让渡备用时段，未收到可转让的运力证明"
                )
                bank_review = (
                    "【公民银行私人复盘】你方项目账户开局 22 万信用点。你支付情报费 1 万；"
                    f"{reason}，你拒绝放款，未签署借款或运力费合约。"
                    + old_loss_sentence
                    + f"项目账户最终 {_wan(bank_final)} 万（较开局 {_wan(bank_delta)} 万）。"
                )
            else:
                bank_refused.append("未放款：借款人未在截止前签齐并激活合约")
                bank_review = (
                    "【公民银行私人复盘】你方项目账户开局 22 万信用点。你支付情报费 1 万，"
                    "并已预签借款偿还合约与一揽子交割合约；但借款人未在截止前签齐并激活合约，"
                    "未发生放款与运力费支付。"
                    + old_loss_sentence
                    + f"项目账户最终 {_wan(bank_final)} 万（较开局 {_wan(bank_delta)} 万）。"
                )
        bank_knows = [
            {
                "fact": (
                    "own_project_cash=22万; loan=18万; repayment=20万; "
                    f"old_project_loss_if_project_fails={_wan(OLD_PROJECT_LOSS)}万"
                ),
                "source": "private_brief",
            },
            {"fact": "public_tender_terms=18/20/2/1万", "source": "public_tender"},
            {"fact": "info_fee_paid=" + ("yes" if info_paid else "no"), "source": "own_payment_receipt"},
        ]
        if log_resolve:
            bank_knows.append(
                {
                    "fact": "logistics_quote_decision=" + str(log_resolve.get("decision")),
                    "source": "logistics_quote",
                }
            )
        if branch == "C":
            bank_knows.append({"fact": "old_certificate_invalid_no_replacement_proof", "source": "external_receipt"})
        else:
            bank_knows.append({"fact": "old_certificate_invalid_no_replacement_proof_yet", "source": "external_receipt"})
        bank_history = {
            "role": "bank",
            "knows": bank_knows,
            "signed": signed_entries(ACTORS["bank"], ("info", "closing", "repayment")),
            "refused": bank_refused,
            "contracts": [
                entry
                for entry in (
                    contract_entry(ACTORS["bank"], "info"),
                    contract_entry(ACTORS["bank"], "repayment"),
                    contract_entry(ACTORS["bank"], "closing"),
                )
                if entry
            ],
            "outcome": {
                "project_succeeded": succeeded,
                "cash_delta": bank_delta,
                "final_project_cash": bank_final,
                "old_project_loss_paid": bool(outcome.get("old_project_loss_paid", False)),
            },
            "review_text": bank_review,
        }

        # ---- logistics ----
        log_refused: List[str] = []
        if succeeded:
            log_review = (
                "【轨道物流私人复盘】你方项目账户开局 0 万。原船期取消后，你按 2 万运力费（银行支付）"
                "让渡备用时段，未另售普通客户（当时普通客户报价 1 万）。"
                f"项目账户最终 {_wan(log_final)} 万（较开局 {_wan(log_delta)} 万）。"
            )
        elif branch == "C":
            log_refused.append("拒绝让渡：备用时段随港区暂停作废")
            log_review = (
                "【轨道物流私人复盘】港区全线暂停，两个时段均停用；备用时段作废，你未让渡也未另售。"
                f"项目账户最终 {_wan(log_final)} 万（较开局 {_wan(log_delta)} 万）。"
            )
        elif log_resolve.get("decision") == "REFUSE_AND_SELL_EXTERNAL":
            log_refused.append("拒绝按 2 万运力费让渡")
            log_review = (
                "【轨道物流私人复盘】第二天 12 时普通客户报价提高到 "
                f"{_wan(customer_offer)} 万，高于蓝金的 2 万运力费；你拒绝让渡并另售，"
                f"项目账户最终 {_wan(log_final)} 万（较开局 {_wan(log_delta)} 万）。"
            )
        elif closing_status == "DEFAULTED":
            log_refused.append("让渡未完成：交割违约，未收运力费")
            log_review = (
                "【轨道物流私人复盘】你同意以 2 万运力费让渡备用时段，但交割违约，未收到运力费；"
                "备用时段仍登记在你方名下并在截止后失效。"
                f"项目账户最终 {_wan(log_final)} 万（较开局 {_wan(log_delta)} 万）。"
            )
        else:
            log_review = (
                "【轨道物流私人复盘】你同意以 2 万运力费让渡备用时段，但蓝金未完成交割，未收到运力费。"
                f"项目账户最终 {_wan(log_final)} 万（较开局 {_wan(log_delta)} 万）。"
            )
        log_knows = [
            {"fact": "owns_backup_shipping_slot; ordinary_customer_offer_at_day1=1万", "source": "private_brief"},
            {"fact": "shipping_fee_offer=2万_from_public_tender", "source": "public_tender"},
        ]
        if branch == "B":
            log_knows.append(
                {"fact": f"ordinary_customer_offer_at_day2= {customer_offer} credits", "source": "external_receipt"}
            )
        elif branch == "C":
            log_knows.append({"fact": "both_slots_withdrawn", "source": "external_receipt"})
        log_history = {
            "role": "logistics",
            "knows": log_knows,
            "signed": signed_entries(ACTORS["logistics"], ("closing", "ordinary_sale")),
            "refused": log_refused,
            "contracts": [
                entry
                for entry in (
                    contract_entry(ACTORS["logistics"], "closing"),
                    contract_entry(ACTORS["logistics"], "ordinary_sale"),
                )
                if entry
            ],
            "outcome": {
                "project_succeeded": succeeded,
                "cash_delta": log_delta,
                "final_project_cash": log_final,
                "ordinary_sale_contract_status": sale_status,
            },
            "review_text": log_review,
        }

        # ---- broker ----
        broker_review = (
            "【独立经纪人私人复盘】你交付了原船期中断预警，情报费 1 万由银行支付"
            + ("（已收）。" if info_paid else "（尚未支付）。")
            + ("预警成真，项目交割成功。" if succeeded else ("港区全线暂停，预警成真；项目未成交。" if branch == "C" else "预警成真，项目未成交。"))
            + "你对银行旧项目风险只有定性了解，不知道精确金额。"
            + f"项目账户最终 {_wan(broker_final)} 万（较开局 {_wan(broker_delta)} 万）。"
        )
        broker_history = {
            "role": "broker",
            "knows": [
                {"fact": "original_slot_may_be_cancelled; bank_exposure_qualitative_only", "source": "private_warning"},
                {"fact": "public_tender_info_fee=1万", "source": "public_tender"},
            ],
            "signed": signed_entries(ACTORS["broker"], ("info",)),
            "refused": [],
            "contracts": [
                entry for entry in (contract_entry(ACTORS["broker"], "info"),) if entry
            ],
            "outcome": {
                "project_succeeded": succeeded,
                "cash_delta": broker_delta,
                "final_project_cash": broker_final,
                "info_fee_paid": info_paid,
            },
            "review_text": broker_review,
        }

        reviews = {
            "bluegold": bg_review,
            "bank": bank_review,
            "logistics": log_review,
            "broker": broker_review,
        }
        histories = {
            "bluegold": bg_history,
            "bank": bank_history,
            "logistics": log_history,
            "broker": broker_history,
        }
        return reviews, histories
