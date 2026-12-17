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
from ifrontier.infra.sqlite.db import get_connection, transaction
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from ifrontier.services import rights as rights_service
from ifrontier.services.contracts import ContractService
from ifrontier.services.game_time import economic_now, parse_time_utc
from ifrontier.services.news import NewsService


from .bluegold_rules import (
    ACTORS,
    CARRIER_ACCOUNT,
    CURRENCY,
    CUSTOMER_ACCOUNT,
    DEADLINE_HOUR,
    DEFAULT_CUSTOMER_OFFER,
    EXTERNAL_AT_HOUR,
    EXTERNAL_INITIAL,
    INFO_FEE,
    ISSUER_ID,
    KIND_SHIPPING_SLOT,
    LOAN_PRINCIPAL,
    LOAN_REPAYMENT,
    NEXT_DAY_HOUR,
    NEXT_DAY_INFLOW,
    OLD_PROJECT_ACCOUNT,
    OLD_PROJECT_LOSS,
    PERSONAL_INITIAL,
    PROJECT_ACCOUNTS,
    PROJECT_INITIAL,
    PUBLIC_NEXT_DAY_FAILURE,
    PUBLIC_NEXT_DAY_SUCCESS,
    PUBLIC_NOTICE_B,
    PUBLIC_NOTICE_C,
    PUBLIC_RESULT_FAILURE_B,
    PUBLIC_RESULT_FAILURE_C,
    PUBLIC_RESULT_SUCCESS,
    REPAYMENT_ACCOUNT,
    ROLES,
    ROLE_LABELS,
    SCENARIO_KEY,
    SCENARIO_SEED,
    SCENARIO_VERSION,
    SELLER_ACCOUNT,
    SELLER_PRICE,
    SHIPPING_FEE,
    SLOT_BUYER,
    SLOT_HOLDER,
    TENDER_TEXT,
    _all_or_nothing,
    _brief_text,
    _day_start,
    _iso,
    _now,
    _policy,
    _resolve_receipts,
    _wan,
    _warning_text,
    bank_decision,
    brief_marker,
    broker_decision,
    closing_contract_terms,
    credits,
    fee_terms,
    independent_loan_terms,
    info_contract_terms,
    logistics_decision,
    next_day_inflow_terms,
    offer_marker,
    old_project_loss_terms,
    ordinary_sale_terms,
    repayment_contract_terms,
    scenario_contract_id,
    scenario_times,
    slot_credential_id,
    slot_subject_id,
    warning_marker,
)
from .bluegold_history import build_personal_history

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
        elif creator == REPAYMENT_ACCOUNT and (
            existing.creator_id != creator
            or existing.required_signers != required_signers
            or json.loads(existing.terms_json) != terms
        ):
            # Never sign a changed external payment on a resumed scenario.
            raise ValueError("unexpected operating inflow contract")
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
        conn = get_connection()
        rows = conn.execute(
            "SELECT payload_json FROM events WHERE contract_id = ? "
            "AND lower(event_type) LIKE '%rule_executed%'",
            (str(contract_id),),
        ).fetchall()
        settlement_ids = set()
        for row in rows:
            payload = json.loads(row["payload_json"] or "{}")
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
                    old_loss=OLD_PROJECT_LOSS,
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
            fees=fee_terms(OLD_PROJECT_LOSS),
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
                fees=fee_terms(OLD_PROJECT_LOSS),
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
            fees=fee_terms(OLD_PROJECT_LOSS),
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
            # A status reference needs a real target even before D3. Only the
            # external payer can sign the draft, at next_day settlement.
            inflow_id = self._create_contract(
                title="次日经营回款（外部结算）",
                terms=next_day_inflow_terms(),
                parties=[REPAYMENT_ACCOUNT],
                required_signers=[REPAYMENT_ACCOUNT],
                creator=REPAYMENT_ACCOUNT,
                signers=[],
                contract_id=scenario_contract_id(seed, "next_day_inflow"),
            )
            repayment_id = self._create_contract(
                title="项目借款次日偿还（公民银行 / 蓝金）",
                terms=repayment_contract_terms(
                    funding_contract_id=funding_contract_id, inflow_contract_id=inflow_id,
                ),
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

        independent_paid = self._contract_cash_received(contracts.get("loan"), PROJECT_ACCOUNTS["bluegold"])
        outcome["independent_loan_received"] = independent_paid
        if succeeded:
            # 1) External next-day operating inflow (real contract + ledger).
            expected_id = scenario_contract_id(state["seed"], "next_day_inflow")
            inflow_id = contracts.get("next_day_inflow") or steps.get("next_day_inflow")
            if inflow_id and inflow_id != expected_id:
                raise ValueError("unexpected operating inflow identity")
            if not inflow_id:
                inflow_id = expected_id
                steps["next_day_inflow"] = inflow_id
                self._save_state(state)
            # Stable step identity is persisted before any external transfer;
            # retries resume the same contract/receipt instead of paying twice.
            inflow_id = self._create_and_run_external(
                title="次日经营回款（外部结算）",
                terms=next_day_inflow_terms(),
                parties=[REPAYMENT_ACCOUNT],
                required_signers=[REPAYMENT_ACCOUNT],
                creator=REPAYMENT_ACCOUNT,
                signers=[REPAYMENT_ACCOUNT],
                runner=REPAYMENT_ACCOUNT,
                contract_id=inflow_id,
            )
            contracts["next_day_inflow"] = inflow_id
            state["contracts"] = contracts
            self._save_state(state)

            # A failed inflow must not trigger repayment, even for legacy terms.
            inflow = self._contract_cash_received(inflow_id, PROJECT_ACCOUNTS["bluegold"])
            if inflow >= NEXT_DAY_INFLOW and repayment_id and self._contract_status(repayment_id) == "ACTIVE":
                self._contracts.run_rules(contract_id=repayment_id, actor_id=ACTORS["bank"])
            repayment_status = self._contract_status(repayment_id)
            outcome.update(
                {
                    "seller_paid": seller_received,
                    "next_day_inflow": inflow,
                    "next_day_inflow_contract_id": inflow_id,
                    "loan_repaid": self._contract_cash_received(repayment_id, PROJECT_ACCOUNTS["bank"]),
                    "repayment_contract_status": repayment_status,
                }
            )
            fact_time = self._last_contract_event_time(closing_id, times["deadline"])
            result_text = PUBLIC_RESULT_SUCCESS
            if inflow == NEXT_DAY_INFLOW and outcome["loan_repaid"] == LOAN_REPAYMENT:
                next_text = PUBLIC_NEXT_DAY_SUCCESS
            elif not inflow:
                next_text = "次日，蓝金已完成交割，指定经营回款尚未到账。"
            else:
                next_text = "次日，蓝金收到经营回款，尚未确认全部清偿。"
        else:
            # A failed purchase cannot cancel a separately funded loan.
            old_loss_id = contracts.get("old_project_loss") or steps.get("old_project_loss")
            if not old_loss_id:
                old_loss_id = scenario_contract_id(state["seed"], "old_project_loss")
                steps["old_project_loss"] = old_loss_id
                self._save_state(state)
            old_loss_id = self._create_and_run_external(
                title="旧项目外部损失结算（公民银行）",
                terms=old_project_loss_terms(OLD_PROJECT_LOSS),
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
                if key == "repayment" and independent_paid > 0:
                    continue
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
            result_text = failure_text
            next_text = PUBLIC_NEXT_DAY_FAILURE

        # The public and private deliveries and the final marker commit together.
        # Contract transfers have their own durable receipts before this point.
        with transaction():
            latest = self._require_state()
            if latest.get("phase") == "finalized":
                return latest
            result_card, result_variant = self._public_news(
                kind="MAJOR_EVENT", text=result_text, actor_id="system",
                at=now_dt, card_key="result", state=state,
            )
            self._chronicle(
                state["chronicle"], at=fact_time, published_at=_iso(now_dt),
                kind="closing", text=result_text, news_card_id=result_card,
                news_variant_id=result_variant, public=True,
            )
            self._chronicle(
                state["chronicle"], at=now_dt, kind="next_day",
                text=next_text, public=True,
            )
            outcome["finalized_at"] = _iso(now_dt)
            state["outcome"] = outcome

            # 3) Private reviews / personal histories, only role-visible facts.
            reviews, histories = build_personal_history(self, state, outcome, OLD_PROJECT_LOSS)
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
