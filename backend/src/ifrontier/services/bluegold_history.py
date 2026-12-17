"""Role-specific Bluegold reviews."""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional
from ifrontier.infra.sqlite.contracts import get_contract as get_contract_record
from ifrontier.infra.sqlite.ledger import get_snapshot
from .bluegold_rules import (
    ACTORS,
    INFO_FEE,
    OLD_PROJECT_ACCOUNT,
    PROJECT_ACCOUNTS,
    _wan,
)

def build_personal_history(
    service, state: Dict[str, Any], outcome: Dict[str, Any], old_loss: float
) -> tuple[Dict[str, str], Dict[str, Dict[str, Any]]]:
    initial = state.get("initial_balances", {})
    contracts = state.get("contracts", {})
    info_id = contracts.get("info")
    closing_id = contracts.get("closing")
    sale_id = contracts.get("ordinary_sale")
    old_loss_id = contracts.get("old_project_loss")
    closing_status = service._contract_status(closing_id)
    sale_status = service._contract_status(sale_id)
    old_loss_received = (
        service._contract_cash_received(old_loss_id, OLD_PROJECT_ACCOUNT)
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
    info_paid = service._contract_cash_received(info_id, PROJECT_ACCOUNTS["broker"]) == INFO_FEE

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
    info_text = "银行已支付情报费 1 万。" if info_paid else "未确认情报费支付。"
    independent = outcome["independent_loan_received"]
    funding = f"独立放款 {_wan(independent)} 万已到账。" if independent else ""
    if succeeded:
        proceeds = _wan(outcome["next_day_inflow"])
        repayment = _wan(outcome["loan_repaid"])
        bg_review = (
            f"【蓝金私人复盘】你方项目账户开局 62 万信用点。{info_text}{funding}"
            f"卖方收到 80 万。次日经营回款 {proceeds} 万，实际偿还银行 {repayment} 万。"
            f"项目账户最终 {_wan(bg_final)} 万（较开局 {_wan(bg_delta)} 万）。"
        )
    elif independent:
        bg_refused.append("独立放款后交割未完成")
        bg_review = (
            f"【蓝金私人复盘】{info_text}{funding}交割未完成。"
            f"项目账户最终 {_wan(bg_final)} 万（较开局 {_wan(bg_delta)} 万）。"
        )
    elif closing_status == "DEFAULTED":
        bg_refused.append("交割违约：未发生放款、运力费或卖方付款")
        bg_review = (
            "【蓝金私人复盘】你方项目账户开局 62 万信用点。"
            "交割时备用船期已失效或资金不足，一揽子交割违约，未发生放款、运力费或卖方付款；"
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
            f"{info_text}{reason}；你未取得备用船期，项目未成交。"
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
        "signed": signed_entries(ACTORS["bluegold"], ("info", "loan", "repayment", "closing")),
        "refused": bg_refused,
        "contracts": [
            entry
            for entry in (
                contract_entry(ACTORS["bluegold"], "info"),
                contract_entry(ACTORS["bluegold"], "loan"),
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
            f"【公民银行私人复盘】你方项目账户开局 22 万信用点。{info_text}{funding}"
            f"交割完成。实际收回 {repayment} 万。"
            f"项目账户最终 {_wan(bank_final)} 万（较开局 {_wan(bank_delta)} 万）。"
            f"你避免了旧项目可能承担的 {_wan(old_loss)} 万损失。"
        )
    elif independent:
        bank_refused.append("独立放款后交割未完成")
        bank_review = (
            f"【公民银行私人复盘】{info_text}{funding}交割未完成。"
            + old_loss_sentence
            + f"项目账户最终 {_wan(bank_final)} 万（较开局 {_wan(bank_delta)} 万）。"
        )
    else:
        if closing_status == "DEFAULTED":
            bank_refused.append("交割违约：未放款、未支付运力费")
            bank_review = (
                f"【公民银行私人复盘】你方项目账户开局 22 万信用点。{info_text}"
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
                f"【公民银行私人复盘】你方项目账户开局 22 万信用点。{info_text}"
                f"{reason}，你拒绝放款，未签署借款或运力费合约。"
                + old_loss_sentence
                + f"项目账户最终 {_wan(bank_final)} 万（较开局 {_wan(bank_delta)} 万）。"
            )
        else:
            bank_refused.append("未放款：借款人未在截止前签齐并激活合约")
            bank_review = (
                f"【公民银行私人复盘】你方项目账户开局 22 万信用点。{info_text}"
                "并已预签借款偿还合约与一揽子交割合约；但借款人未在截止前签齐并激活合约，"
                "未发生放款与运力费支付。"
                + old_loss_sentence
                + f"项目账户最终 {_wan(bank_final)} 万（较开局 {_wan(bank_delta)} 万）。"
            )
    bank_knows = [
        {
            "fact": (
                "own_project_cash=22万; loan=18万; repayment=20万; "
                f"old_project_loss_if_project_fails={_wan(old_loss)}万"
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
        "signed": signed_entries(ACTORS["bank"], ("info", "loan", "closing", "repayment")),
        "refused": bank_refused,
        "contracts": [
            entry
            for entry in (
                contract_entry(ACTORS["bank"], "info"),
                contract_entry(ACTORS["bank"], "loan"),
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
