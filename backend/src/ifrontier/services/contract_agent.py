from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional
from uuid import uuid4

from ifrontier.infra.sqlite.contract_agent import (
    clear_contract_agent_context,
    load_contract_agent_context,
    save_contract_agent_context,
)
from ifrontier.core.logger import get_logger
from ifrontier.infra.llm.client import LlmClient, extract_first_message_text
from ifrontier.services.contract_funding import (
    ContractFundingAssessment,
    assess_contract_funding,
    funding_fingerprint,
)

_log = get_logger(__name__)


@dataclass(frozen=True)
class ContractDraftResult:
    draft_id: str
    template_id: str
    contract_create: Dict[str, Any]
    explanation: str
    questions: List[str]
    risk_rating: str


@dataclass(frozen=True)
class ContractAuditResult:
    audit_id: str
    contract_id: str
    summary: str
    issues: List[str]
    questions: List[str]
    risk_rating: str


class ContractAgent:
    @staticmethod
    def _ensure_default_policies(terms: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(terms, dict):
            terms = {"transfers": [], "rules": [], "clauses": []}

        clauses = terms.get("clauses")
        if not isinstance(clauses, list):
            terms["clauses"] = []

        dp = terms.get("default_policy")
        if not isinstance(dp, dict):
            dp = {}
        dp.setdefault("kind", "DEFAULT_PARTIAL_FILL")
        params = dp.get("params")
        if not isinstance(params, dict):
            params = {}
        params.setdefault("min_fill_ratio", 0.0)
        params.setdefault("penalty_bps", 0)
        dp["params"] = params
        terms["default_policy"] = dp

        reserved = terms.get("reserved_default_policies")
        if not isinstance(reserved, list):
            reserved = []
        if not any(isinstance(x, dict) and x.get("kind") == "DEFAULT_LIQUIDATE_THEN_HAIRCUT" for x in reserved):
            reserved.append({"kind": "DEFAULT_LIQUIDATE_THEN_HAIRCUT", "params": {}})
        terms["reserved_default_policies"] = reserved
        return terms

    def draft(self, *, actor_id: str, natural_language: str) -> ContractDraftResult:
        text = (natural_language or "").strip()
        if not text:
            raise ValueError("natural_language is required")

        ctx_rec = load_contract_agent_context(actor_id)
        ctx = dict(ctx_rec.context) if ctx_rec is not None else {}

        llm = LlmClient.for_task(task="contract_draft")
        if llm is not None:
            llm_res = self._draft_with_llm(actor_id=actor_id, natural_language=text, context=ctx, llm=llm)
            if llm_res is not None:
                ctx["last_draft"] = {
                    "draft_id": llm_res.draft_id,
                    "template_id": llm_res.template_id,
                    "natural_language": text,
                    "contract": llm_res.contract_create,
                }
                save_contract_agent_context(actor_id=actor_id, context=ctx)
                return llm_res

        template_id = "UNKNOWN"
        contract: Dict[str, Any] | None = None
        questions: List[str] = []
        explanation = ""
        risk = "LOW"

        # Template A: 一对一直接转账（现金）
        # 例："我给 user:b 转 1000 现金" / "给 Bob 转 1000"（需要补充对手方 ID）
        m = re.search(r"(给|向)\s*(?P<to>[^\s]+)\s*(转|支付)\s*(?P<amount>\d+(?:\.\d+)?)\s*(现金|元)?", text)
        if m:
            template_id = "P2P_CASH_TRANSFER"
            to_id = str(m.group("to") or "").strip()
            amount = float(m.group("amount"))
            if not to_id:
                questions.append("请提供收款方的 user_id（例如 user:alice）。")
            if amount <= 0:
                questions.append("转账金额需要大于 0。")

            parties = [actor_id]
            required_signers = [actor_id]
            participation_mode = "OPT_IN"
            invited_parties: List[str] = []
            if to_id:
                invited_parties = [to_id]
                parties = [actor_id, to_id]
                required_signers = [actor_id, to_id]

            terms = {
                "transfers": [
                    {
                        "from": actor_id,
                        "to": to_id or "<TO_BE_CONFIRMED>",
                        "asset_type": "CASH",
                        "symbol": "CASH",
                        "quantity": amount,
                    }
                ],
                "rules": [],
            }
            terms = self._ensure_default_policies(terms)

            contract = {
                "actor_id": actor_id,
                "kind": "P2P_CASH_TRANSFER",
                "title": f"现金转账：{actor_id} -> {to_id or '待确认'}",
                "terms": terms,
                "parties": parties,
                "required_signers": required_signers,
                "participation_mode": participation_mode,
                "invited_parties": invited_parties,
            }

            explanation = (
                "我将你的指令理解为：你希望向对方进行一次性现金转账。\n"
                "这份契约的核心是：在契约结算时，从你的账户扣除约定现金，并增加到对方账户。\n"
                "风险点：请确认收款方身份与金额；转账属于不可逆的资金流出。"
            )
            risk = "LOW" if to_id and amount <= 10000 else "MEDIUM"

        # Template B: 简单一对一股票现货交易（现金换股票）
        # 例："我用 2000 现金向 user:b 买 10 股 BLUEGOLD 单价 200"
        if contract is None:
            m2 = re.search(
                r"(向|跟)\s*(?P<counter>[^\s]+)\s*(买|购买)\s*(?P<qty>\d+(?:\.\d+)?)\s*(股)?\s*(?P<symbol>[A-Z0-9_\-]+)\s*(单价|价格)?\s*(?P<price>\d+(?:\.\d+)?)?",
                text,
            )
            if m2:
                template_id = "P2P_EQUITY_TRADE"
                counter = str(m2.group("counter") or "").strip()
                qty = float(m2.group("qty"))
                symbol = str(m2.group("symbol") or "").strip().upper()
                price_raw = m2.group("price")
                price = float(price_raw) if price_raw else None

                if not counter:
                    questions.append("请提供对手方的 user_id（例如 user:bob）。")
                if qty <= 0:
                    questions.append("数量需要大于 0。")
                if not symbol:
                    questions.append("请提供股票代码（例如 BLUEGOLD）。")
                if price is None:
                    questions.append("请提供单价（例如 单价 12.5）。")
                if price is not None and price <= 0:
                    questions.append("单价需要大于 0。")

                parties = [actor_id]
                required_signers = [actor_id]
                participation_mode = "OPT_IN"
                invited_parties: List[str] = []
                if counter:
                    invited_parties = [counter]
                    parties = [actor_id, counter]
                    required_signers = [actor_id, counter]

                cash_amount = float(price * qty) if (price is not None) else 0.0

                terms = {
                    "transfers": [
                        {
                            "from": actor_id,
                            "to": counter or "<COUNTERPARTY_TO_BE_CONFIRMED>",
                            "asset_type": "CASH",
                            "symbol": "CASH",
                            "quantity": cash_amount,
                        },
                        {
                            "from": counter or "<COUNTERPARTY_TO_BE_CONFIRMED>",
                            "to": actor_id,
                            "asset_type": "EQUITY",
                            "symbol": symbol,
                            "quantity": qty,
                        },
                    ],
                    "rules": [],
                    "pricing": {"price": price, "currency": "CASH"},
                }
                terms = self._ensure_default_policies(terms)

                contract = {
                    "actor_id": actor_id,
                    "kind": "P2P_EQUITY_TRADE",
                    "title": f"现货交易：{actor_id} 买入 {qty} 股 {symbol}",
                    "terms": terms,
                    "parties": parties,
                    "required_signers": required_signers,
                    "participation_mode": participation_mode,
                    "invited_parties": invited_parties,
                }

                explanation = (
                    "我将你的指令理解为：你希望与对手方进行一笔‘现金换股票’的现货交易。\n"
                    "你支付现金，对方交付约定数量的股票。\n"
                    "风险点：需要确认对手方是否真实持有该股票；以及价格是否合理。"
                )
                risk = "MEDIUM"

        # Template C: 对赌/对冲契约 (Bet/Wager)
        # 例："Bet 1000 cash with user:bob on BLUEGOLD > 150"
        if contract is None:
            m3 = re.search(
                r"(?P<bet_type>Bet|对赌|赌)\s*(?P<amount>\d+(?:\.\d+)?)\s*(cash|现金)?\s*(with|跟|向)\s*(?P<counter>[^\s]+)\s*(on|关于|对于)?\s*(?P<symbol>[A-Z0-9_\-]+)\s*(?P<op>>|<|>=|<=|==)\s*(?P<target>\d+(?:\.\d+)?)",
                text,
                re.IGNORECASE
            )
            if m3:
                template_id = "P2P_PRICE_WAGER"
                counter = str(m3.group("counter") or "").strip()
                amount = float(m3.group("amount"))
                symbol = str(m3.group("symbol") or "").strip().upper()
                op_map = {">": "gt", "<": "lt", ">=": "gte", "<=": "lte", "==": "eq"}
                op_raw = m3.group("op")
                op = op_map.get(op_raw, "gt")
                target = float(m3.group("target"))

                invited_parties = [counter] if counter else []
                parties = [actor_id, counter] if counter else [actor_id]
                
                # 构建契约条款：如果触发条件，B 向 A 转账；否则 A 向 B 转账（或者 A 预质押）
                # 这里简化为：结算时根据价格决定 1000 块归谁
                terms = {
                    "transfers": [
                        {
                            "from": counter or "<COUNTERPARTY>",
                            "to": actor_id,
                            "asset_type": "CASH",
                            "symbol": "CASH",
                            "quantity": amount,
                            "condition": {
                                "var": f"price:{symbol}",
                                "op": op,
                                "val": target
                            }
                        },
                        {
                            "from": actor_id,
                            "to": counter or "<COUNTERPARTY>",
                            "asset_type": "CASH",
                            "symbol": "CASH",
                            "quantity": amount,
                            "condition": {
                                "var": f"price:{symbol}",
                                "op": "not_" + op if not op.startswith("not_") else op[4:], # 粗略逻辑
                                "val": target
                            }
                        }
                    ],
                    "rules": []
                }
                terms = self._ensure_default_policies(terms)

                contract = {
                    "actor_id": actor_id,
                    "kind": "P2P_PRICE_WAGER",
                    "title": f"价格对赌：{symbol} {op_raw} {target}",
                    "terms": terms,
                    "parties": parties,
                    "required_signers": parties,
                    "participation_mode": "OPT_IN",
                    "invited_parties": invited_parties,
                }
                explanation = f"这是一个对赌协议：如果 {symbol} 的价格 {op_raw} {target}，你将赢得 {amount} 现金；否则你将输掉同等金额。"
                risk = "HIGH"

        if contract is None:
            template_id = "UNKNOWN"
            questions.extend(
                [
                    "我没能明确识别契约类型。你是要：转账、买卖股票、还是借款/对赌？",
                    "请提供对手方 user_id（例如 user:alice）。",
                ]
            )
            contract = {
                "actor_id": actor_id,
                "kind": "UNKNOWN",
                "title": "待澄清的契约草案",
                "terms": self._ensure_default_policies({"transfers": [], "rules": []}),
                "parties": [actor_id],
                "required_signers": [actor_id],
                "participation_mode": "ALL_SIGNERS",
                "invited_parties": [],
            }
            explanation = "我需要你补充一些关键信息后才能生成可执行的契约草案。"
            risk = "HIGH"

        ctx["last_draft"] = {
            "draft_id": str(uuid4()),
            "template_id": template_id,
            "natural_language": text,
            "contract": contract,
        }
        save_contract_agent_context(actor_id=actor_id, context=ctx)

        return ContractDraftResult(
            draft_id=str(uuid4()),
            template_id=template_id,
            contract_create=contract,
            explanation=explanation,
            questions=questions,
            risk_rating=risk,
        )

    def append_edit_context(
        self,
        *,
        actor_id: str,
        base_contract_create: Dict[str, Any],
        instruction: str,
    ) -> None:
        ctx_rec = load_contract_agent_context(actor_id)
        ctx = dict(ctx_rec.context) if ctx_rec is not None else {}

        edits = ctx.get("edit_history")
        if not isinstance(edits, list):
            edits = []

        edits.append(
            {
                "edit_id": str(uuid4()),
                "instruction": str(instruction or ""),
                "base_contract_create": dict(base_contract_create or {}),
            }
        )

        ctx["edit_history"] = edits
        ctx["working_contract"] = dict(base_contract_create or {})
        save_contract_agent_context(actor_id=actor_id, context=ctx)

    def audit_contract(
        self,
        *,
        actor_id: str,
        contract_id: str,
        contract_snapshot: Dict[str, Any],
        force: bool = False,
    ) -> ContractAuditResult:
        ctx_rec = load_contract_agent_context(actor_id)
        ctx = dict(ctx_rec.context) if ctx_rec is not None else {}

        audits = ctx.get("contract_audits")
        if not isinstance(audits, dict):
            audits = {}

        cached = audits.get(contract_id)
        # The funding verdict depends on the actor's confirmed cash, so a
        # cached audit is reused only while the cheap funding fingerprint is
        # unchanged.  A changed balance/contract state forces a recompute
        # instead of returning a stale "sufficient" verdict.
        fingerprint = funding_fingerprint(
            actor_id=actor_id, contract_snapshot=contract_snapshot
        )
        if (
            (not force)
            and isinstance(cached, dict)
            and fingerprint != "unavailable"
            and cached.get("funding_fingerprint") == fingerprint
        ):
            return ContractAuditResult(
                audit_id=str(cached.get("audit_id") or ""),
                contract_id=str(cached.get("contract_id") or contract_id),
                summary=str(cached.get("summary") or ""),
                issues=list(cached.get("issues") or []),
                questions=list(cached.get("questions") or []),
                risk_rating=str(cached.get("risk_rating") or "LOW"),
            )

        # Read-only: the report never pays, reserves or settles anything.  The
        # compact funding verdict is merged into the audit output for the
        # actor only; the full report is never returned to the counterparty.
        funding = assess_contract_funding(
            actor_id=actor_id, contract_snapshot=contract_snapshot
        )

        llm = LlmClient.for_task(task="contract_audit")
        if llm is None:
            res = ContractAuditResult(
                audit_id=str(uuid4()),
                contract_id=contract_id,
                summary=(
                    funding.summary
                    + "（未配置审计模型：以上为确定性资金核验，不是模型结论。）"
                ),
                issues=list(funding.issues),
                questions=list(funding.questions),
                risk_rating=funding.risk_floor,
            )
            audits[contract_id] = {
                "audit_id": res.audit_id,
                "contract_id": res.contract_id,
                "summary": res.summary,
                "issues": res.issues,
                "questions": res.questions,
                "risk_rating": res.risk_rating,
                "funding_fingerprint": fingerprint,
            }
            ctx["contract_audits"] = audits
            save_contract_agent_context(actor_id=actor_id, context=ctx)
            return res

        llm_res = self._audit_with_llm(
            actor_id=actor_id,
            contract_id=contract_id,
            contract_snapshot=contract_snapshot,
            llm=llm,
            funding=funding,
        )
        if llm_res is None:
            # A model outage must not hide a deterministic cash gap.  Return
            # the funding-only audit and do not cache it, so the next audit
            # can retry the model.
            return ContractAuditResult(
                audit_id=str(uuid4()),
                contract_id=contract_id,
                summary=(
                    funding.summary
                    + "（审计模型调用/解析失败：以上为确定性资金核验，不是模型结论。）"
                ),
                issues=list(funding.issues),
                questions=list(funding.questions),
                risk_rating=funding.risk_floor,
            )

        res = self._merge_funding_audit(
            llm_res, funding, contract_id=contract_id
        )
        audits[contract_id] = {
            "audit_id": res.audit_id,
            "contract_id": res.contract_id,
            "summary": res.summary,
            "issues": res.issues,
            "questions": res.questions,
            "risk_rating": res.risk_rating,
            "funding_fingerprint": fingerprint,
        }
        ctx["contract_audits"] = audits
        save_contract_agent_context(actor_id=actor_id, context=ctx)
        return res

    @staticmethod
    def _merge_funding_audit(
        llm_res: ContractAuditResult,
        funding: ContractFundingAssessment,
        *,
        contract_id: str,
    ) -> ContractAuditResult:
        """Keep the deterministic funding warnings even when a model answers.

        The model cannot downgrade a known cash shortfall or hide unmodeled
        obligations; its summary is appended after the deterministic headline.
        """

        risk_order = {"LOW": 0, "MEDIUM": 1, "HIGH": 2}
        llm_risk = str(llm_res.risk_rating or "LOW").upper()
        if llm_risk not in risk_order:
            llm_risk = "LOW"
        floor = str(funding.risk_floor or "LOW").upper()
        if floor not in risk_order:
            floor = "LOW"
        risk = llm_risk if risk_order[llm_risk] >= risk_order[floor] else floor

        issues: List[str] = []
        for raw in list(funding.issues) + list(llm_res.issues):
            text = str(raw).strip()
            if text and text not in issues:
                issues.append(text)
        questions: List[str] = []
        for raw in list(funding.questions) + list(llm_res.questions):
            text = str(raw).strip()
            if text and text not in questions:
                questions.append(text)

        summary_parts = [funding.summary]
        llm_summary = str(llm_res.summary or "").strip()
        if llm_summary and llm_summary.lower() != "llm not configured":
            summary_parts.append(llm_summary)

        return ContractAuditResult(
            audit_id=str(llm_res.audit_id or uuid4()),
            contract_id=str(contract_id),
            summary="\n".join(summary_parts),
            issues=issues,
            questions=questions,
            risk_rating=risk,
        )

    def _audit_with_llm(
        self,
        *,
        actor_id: str,
        contract_id: str,
        contract_snapshot: Dict[str, Any],
        llm: LlmClient,
        funding: ContractFundingAssessment | None = None,
    ) -> ContractAuditResult | None:
        system = (
            "你是财务审计官(Financial Auditor)，仅输出合规JSON，禁止输出任何额外文字、注释、符号。",
            "目标：对收到的契约进行风险解释与质疑，给出清晰摘要、潜在问题、需要追问的点，并给出风险评级。",
            "输出结构固定：{\"audit_id\":\"...\",\"contract_id\":\"...\",\"summary\":\"...\",\"issues\":[...],\"questions\":[...],\"risk_rating\":\"LOW|MEDIUM|HIGH\"}",
            "issues/questions 必须是字符串数组，可以为空数组。",
            "summary 必须是简明中文段落，优先解释 transfers/触发条件/对我方资金与仓位影响。",
            "9. funding_evidence 是账户系统的只读资金核验（可用现金、已知支出、缺口、未知义务、无锁资模型）。若存在资金缺口、现金需求 unknown、未知债务/担保或报告不可用，必须在 summary、issues、questions 中明确说明；不得把未知义务或未知支出当作 0，也不得把挂单意向当作已冻结资金。",
            "10. 存在 shortfall 时 risk_rating 必须为 HIGH；存在 unknown、已知支出但未建模义务或无锁资模型时，不得低于 funding_evidence.risk_floor。",
            "禁止输出非JSON内容。",
        )
        system_str = "\n".join(system)

        user = (
            "请输出 JSON，结构如下："
            "{\"audit_id\":\"...\",\"contract_id\":\"...\",\"summary\":\"...\",\"issues\":[...],\"questions\":[...],\"risk_rating\":\"LOW|MEDIUM|HIGH\"}.\n"
            f"actor_id: {actor_id}\n"
            f"contract_id: {contract_id}\n"
            f"contract_snapshot_json: {json.dumps(contract_snapshot or {}, ensure_ascii=False)}\n"
            f"funding_evidence_json: {json.dumps(funding.to_evidence() if funding is not None else {}, ensure_ascii=False)}\n"
        )

        try:
            resp = llm.chat_completions(system=system_str, user=user, temperature=0.2, max_tokens=800)
            text = extract_first_message_text(resp)
            clean_text = text.strip()
            start_idx = clean_text.find("{")
            end_idx = clean_text.rfind("}")
            if start_idx != -1 and end_idx != -1:
                clean_text = clean_text[start_idx : end_idx + 1]
            obj = json.loads(clean_text)
        except Exception as exc:
            _log.warning("Audit LLM failed: %s", exc)
            return None

        if not isinstance(obj, dict):
            return None

        audit_id = str(obj.get("audit_id") or uuid4())
        summary = str(obj.get("summary") or "")
        issues_raw = obj.get("issues")
        questions_raw = obj.get("questions")
        issues = [str(x) for x in (issues_raw or [])] if isinstance(issues_raw, list) else []
        questions = [str(x) for x in (questions_raw or [])] if isinstance(questions_raw, list) else []
        risk = str(obj.get("risk_rating") or "LOW").upper()
        if risk not in {"LOW", "MEDIUM", "HIGH"}:
            risk = "LOW"

        return ContractAuditResult(
            audit_id=audit_id,
            contract_id=str(obj.get("contract_id") or contract_id),
            summary=summary,
            issues=issues,
            questions=questions,
            risk_rating=risk,
        )

    def _draft_with_llm(
        self,
        *,
        actor_id: str,
        natural_language: str,
        context: Dict[str, Any],
        llm: LlmClient,
    ) -> ContractDraftResult | None:
        _log.debug("Attempting LLM draft for %s", actor_id)
        system = (
            "你是财务经理(Contract Agent)，仅输出合规JSON，禁止输出任何额外文字、注释、符号。",
            "契约为**结构化可执行合约(DSL)**：履约/触发/时间/计算逻辑由 terms.rules 规则对象驱动执行。",
            "字段规范（强制严格执行）：",
            "1. 顶层结构固定：{\"template_id\":\"...\",\"contract_create\":{...},\"explanation\":\"...\",\"questions\":[],\"risk_rating\":\"LOW|MEDIUM|HIGH\"}",
            "2. contract_create必填：kind/title/terms/parties/required_signers/participation_mode/invited_parties",
            "   可选：trigger_policy。用于显式配置执行策略；格式示例：{\"activate\":{\"actor_scope\":\"CREATOR_ONLY\"},\"settle\":{\"actor_scope\":\"ANY_PARTY\"},\"run_rules\":{\"actor_scope\":\"ANY_PARTY\",\"execution_mode\":\"MANUAL_OR_SCHEDULED\"}}。",
            "3. terms 必填结构：clauses/rules/transfers/default_policy/reserved_default_policies",
            "   3.1 clauses: 人类可读条款文本数组(list[str])，用于展示与审计，不参与机器执行。",
            "   3.2 rules: 可执行规则数组(list[object])。每条规则对象字段：",
            "       - rule_id: 字符串，唯一标识",
            "       - schedule: {type: 'once' | 'interval', interval_seconds?: number, max_runs?: number}；注意：type='interval' 时必须提供 interval_seconds 与 max_runs",
            "       - condition: JSON 布尔表达式（标准语法，仅允许 op/args 或 op/left/right 形式；也允许直接 true/false）。",
            "         允许：{\"op\":\"and\",\"args\":[...]}/{\"op\":\"or\",\"args\":[...]}/{\"op\":\"not\",\"arg\":...}/{\"op\":\"==\",\"left\":...,\"right\":...} 等。",
            "         禁止：{\"==\":[...]}、{\"and\":[...]} 这类简写（会导致执行失败）。",
            "         变量只允许：{\"var\":\"cash:<account_id>\"} / {\"var\":\"pos:<account_id>:<symbol>\"} / {\"var\":\"price:<symbol>\"} / {\"var\":\"contract.status\"} / {\"var\":\"contract.runs:<rule_id>\"}",
            "       - actions: {transfers: [ {from,to,asset_type(CASH|EQUITY),symbol,quantity} ] }",
            "   3.3 transfers: 仅用于兼容 legacy 一次性结算（可留空数组）。更推荐把所有履约动作放入 rules.actions.transfers。",
            "   3.4 quantity 可为数字或 {\"expr\":<expr>}；expr 支持 op(add/sub/mul/div/min/max)、args、变量引用必须写成 {\"var\":\"cash:<account_id>\"}/{\"var\":\"pos:<account_id>:<symbol>\"}/{\"var\":\"price:<symbol>\"}/{\"var\":\"contract.runs:<contract_id>:<rule_id>\"}。",
            "       禁止写成 {\"op\":\"var\",\"args\":...}，也不要把变量包在 expr.var 之外的自定义结构里。",
            "       正确示例：{\"quantity\":{\"expr\":{\"var\":\"cash:user:chen\"}}} / {\"quantity\":{\"expr\":{\"op\":\"mul\",\"args\":[{\"var\":\"price:BLUEGOLD\"},2]}}}",
            "   3.5 default_policy 固定为 DEFAULT_PARTIAL_FILL；reserved_default_policies 固定包含 DEFAULT_LIQUIDATE_THEN_HAIRCUT",
            "4. parties/required_signers/invited_parties 均为用户ID数组(list[str])，元素如 'user:alice'；不要输出对象数组。",
            "7. 执行时机约束（强制遵守）：规则只会在合约进入 ACTIVE 后被调度执行。若希望签署完成立刻执行一次性转账，请使用 schedule.type='once' 且 condition=true；不要写 condition=contract.status=='SIGNED'。",
            "8. 账户与资产规范（强制遵守）：所有 user_id/account_id 一律小写（例如 user:chen）；现金必须 asset_type='CASH' 且 symbol='CASH'；股票/权益必须 asset_type='EQUITY' 且 symbol 为证券代码（如 BLUEGOLD）。",
            "5. explanation: 用中文解释契约将如何执行（重点解释 rules 的触发/时间/资金流向），可引用 clauses 摘要",
            "6. risk_rating仅可选LOW/MEDIUM/HIGH，questions可为空数组",
            "禁止行为：禁止输出非JSON内容；禁止把可执行逻辑塞进 clauses 文本；禁止输出无法解析为 JSON 的内容。"
        )
        # 将元组转换为单行或多行字符串，具体取决于模型偏好，此处合并
        system_str = "\n".join(system)

        user = (
            "请输出 JSON，结构如下："
            "{\"template_id\":\"...\",\"contract_create\":{...},\"explanation\":\"...\",\"questions\":[...],\"risk_rating\":\"LOW|MEDIUM|HIGH\"}.\n"
            f"actor_id: {actor_id}\n"
            f"natural_language: {natural_language}\n"
            f"context_json: {json.dumps(context or {}, ensure_ascii=False)}\n"
        )

        try:
            resp = llm.chat_completions(system=system_str, user=user, temperature=0.2, max_tokens=1000)
            text = extract_first_message_text(resp)
            _log.debug("LLM Raw Response: %s...", text[:200])
            
            # v0.2: 使用更鲁棒的 JSON 提取方法
            clean_text = text.strip()
            start_idx = clean_text.find("{")
            end_idx = clean_text.rfind("}")
            if start_idx != -1 and end_idx != -1:
                clean_text = clean_text[start_idx : end_idx + 1]
            
            obj = json.loads(clean_text)
        except Exception as exc:
            _log.warning("LLM error or parsing failed: %s", exc)
            return None

        if not isinstance(obj, dict):
            _log.warning("LLM returned non-dict object")
            return None

        template_id = str(obj.get("template_id") or "LLM")
        contract_create = obj.get("contract_create")
        if not isinstance(contract_create, dict):
            return None

        # 最小修正：确保 actor_id 写入草案，便于后续对接 /contracts/create
        contract_create.setdefault("actor_id", actor_id)
        contract_create.setdefault("terms", {"transfers": [], "rules": [], "clauses": []})
        if not isinstance(contract_create.get("terms"), dict):
            contract_create["terms"] = {"transfers": [], "rules": [], "clauses": []}
        contract_create["terms"] = self._ensure_default_policies(dict(contract_create.get("terms") or {}))

        explanation = str(obj.get("explanation") or "")
        questions = obj.get("questions")
        if not isinstance(questions, list):
            questions = []
        questions = [str(x) for x in questions if x]

        risk_rating = str(obj.get("risk_rating") or "MEDIUM").upper()
        if risk_rating not in {"LOW", "MEDIUM", "HIGH"}:
            risk_rating = "MEDIUM"

        return ContractDraftResult(
            draft_id=str(uuid4()),
            template_id=template_id,
            contract_create=contract_create,
            explanation=explanation,
            questions=questions,
            risk_rating=risk_rating,
        )

    def get_context(self, *, actor_id: str) -> Dict[str, Any]:
        rec = load_contract_agent_context(actor_id)
        if rec is None:
            return {}
        return dict(rec.context or {})

    def clear_context(self, *, actor_id: str) -> None:
        clear_contract_agent_context(actor_id)
