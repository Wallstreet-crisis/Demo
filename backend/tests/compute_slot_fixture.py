"""Test-only fixture for the P5 "scarce compute window" free-economy scenario.

This module is deliberately *not* production code and is not imported by
``ifrontier``.  It builds a small, throw-away market out of the existing
primitives only:

* accounts / cash from ``infra.sqlite.ledger`` (no new asset or ledger rule);
* one expiring RIGHT (``services.rights``, kind is just a label; the engine
  never branches on it);
* ordinary ``ContractService`` rules with explicit ``min_fill_ratio=1.0``
  (a short leg yields zero payment + DEFAULTED, never a half payment);
* public and private messages through ``NewsService``;
* deterministic actor policies that read only the evidence a role actually
  received (offers, its own books, a purchased clue, public notices).

World (one credit = one unit; every role is a separate account):

    account                     controller      cash    role
    project:atlas               user:atlas     60,000   wants a window for a client job
    project:vector              user:vector   100,000   competing buyer / own project
    project:bank                user:bank     120,000   financier; private old exposure 30,000
    project:ally                user:ally      50,000   co-investor for a joint bid
    project:holder              user:holder         0   holds the scarce window right
    project:retail              user:retail    55,000   ordinary buyer / early reseller
    user:oracle                 user:oracle    20,000   holds a private clue
    external:client             external:client 160,000 end customer, pays 150,000 on delivery
    external:grid               external:grid   3,000   issuer of the window right
    external:escrow             external:escrow 5,000   neutral pool for a joint-bid split
    external:old_project        external:old_project 0  bank's private old-project loss sink

Personal accounts ``user:atlas`` ... ``user:retail`` each start with 5,000 so
that a depleted project account (``project:*``) never locks the human/agent
controller out of signing or triggering later steps (the existing bankruptcy
rule applies per account).  That mirrors the blue-gold separation between a
project budget and the operator's personal account; no threshold is changed.

Signing convention (account_authority / contract_authority): every outgoing
leg's controller signs.  ``project:X`` requires ``user:X`` to sign (the project
identity's own signature does not authorize the debit), ``user:X`` signs as
itself and ``external:X`` signs as itself.  ``Market.open_contract`` puts every
payer controller in ``parties`` / ``required_signers`` and signs all parties by
default, so tests never depend on an unsigned payer.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable, Mapping, Sequence

from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite.contracts import get_contract as get_contract_record
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from ifrontier.infra.sqlite.rights import list_right_events
from ifrontier.services import rights as rights_service
from ifrontier.services.contracts import ContractService
from ifrontier.services.news import NewsService


# ---------------------------------------------------------------------------
# Timeline (game clock; tests set IF_GAME_NOW_UTC before each service action)
# ---------------------------------------------------------------------------

T0 = "2026-12-18T09:00:00+00:00"        # opening, private briefs, clue
T1 = "2026-12-18T11:00:00+00:00"        # first round: offers / lock / early sales
T1_10 = "2026-12-18T11:10:00+00:00"
T1_20 = "2026-12-18T11:20:00+00:00"
T1_30 = "2026-12-18T11:30:00+00:00"
T1_40 = "2026-12-18T11:40:00+00:00"
T2 = "2026-12-18T13:00:00+00:00"        # external node state; Vector public bid; lock expiry
T2_05 = "2026-12-18T13:05:00+00:00"
T2_10 = "2026-12-18T13:10:00+00:00"
T3 = "2026-12-18T14:00:00+00:00"        # client delivery / closing after resolution
T3_10 = "2026-12-18T14:10:00+00:00"
T3_15 = "2026-12-18T14:15:00+00:00"
DEADLINE = "2026-12-18T16:00:00+00:00"  # window right expires
T_AFTER = "2026-12-18T16:00:01+00:00"
T_END = "2026-12-18T17:00:00+00:00"
LOCK_UNTIL = T2


# ---------------------------------------------------------------------------
# Accounts, labels, initial state
# ---------------------------------------------------------------------------

ATLAS = "project:atlas"
VECTOR = "project:vector"
BANK = "project:bank"
ALLY = "project:ally"
HOLDER = "project:holder"
RETAIL = "project:retail"

U_ATLAS = "user:atlas"
U_VECTOR = "user:vector"
U_BANK = "user:bank"
U_ALLY = "user:ally"
U_HOLDER = "user:holder"
U_RETAIL = "user:retail"
U_ORACLE = "user:oracle"

CLIENT = "external:client"
GRID = "external:grid"
ESCROW = "external:escrow"
OLD_PROJECT = "external:old_project"

ROLE_ACCOUNTS = (ATLAS, VECTOR, BANK, ALLY, HOLDER, RETAIL, U_ORACLE, CLIENT, GRID, ESCROW, OLD_PROJECT)
NEWS_ROLES = (U_ATLAS, U_VECTOR, U_BANK, U_ALLY, U_HOLDER, U_RETAIL, U_ORACLE, CLIENT)

INITIAL_CASH: dict[str, float] = {
    ATLAS: 60_000.0,
    VECTOR: 100_000.0,
    BANK: 120_000.0,
    ALLY: 50_000.0,
    HOLDER: 0.0,
    RETAIL: 55_000.0,
    U_ATLAS: 5_000.0,
    U_VECTOR: 5_000.0,
    U_BANK: 5_000.0,
    U_ALLY: 5_000.0,
    U_HOLDER: 5_000.0,
    U_RETAIL: 5_000.0,
    U_ORACLE: 20_000.0,
    CLIENT: 160_000.0,
    GRID: 3_000.0,
    ESCROW: 5_000.0,
    OLD_PROJECT: 0.0,
}
OWNER_TYPES = {
    ATLAS: "project",
    VECTOR: "project",
    BANK: "project",
    ALLY: "project",
    HOLDER: "project",
    RETAIL: "project",
    **{role: "user" for role in (U_ATLAS, U_VECTOR, U_BANK, U_ALLY, U_HOLDER, U_RETAIL, U_ORACLE)},
    CLIENT: "external",
    GRID: "external",
    ESCROW: "external",
    OLD_PROJECT: "external",
}

# Economic inputs (all are visible to at least one role; see decision policies)
RESERVE = 50_000.0            # holder's minimum acceptable price
BANK_OLD_EXPOSURE = 30_000.0  # bank's private old-project exposure
BANK_CAP = 30_000.0           # bank's maximum direct-pay / loan principal
BANK_FEE = 5_000.0            # bank's flat service fee
VECTOR_CEILING = 80_000.0     # Vector's authorised bid in the clue scenario
CLIENT_PRICE = 150_000.0      # end customer's payment on delivery
RETAIL_OFFER = 55_000.0       # ordinary buyer's private offer
ATLAS_CASH = 60_000.0
SLOT_PRICE_90 = 90_000.0
SLOT_PRICE_85 = 85_000.0
SLOT_PRICE_95 = 95_000.0
INFO_FEE = 8_000.0
LOCK_FEE = 5_000.0
OLD_LOSS = 30_000.0

RIGHT_ID = "win-cluster-alpha-001"
RIGHT_KIND = "COMPUTE_SLOT"
RIGHT_SUBJECT = "cluster:alpha:window"

# News markers: private facts that must never leak into public output.
CLUE_MARKER = "CLUE-VECTOR-CEILING"
BANK_EXPOSURE_MARKER = "PRIVATE-BANK-OLD-EXPOSURE"
INFO_FEE_MARKER = "PRIVATE-INFO-FEE"
REPAY_MARKER = "PRIVATE-REPAY"

TENDER_TEXT = (
    "【算力市场公告】星环节点释放一个独占算力时段，2026-12-18 16:00 前可登记转让；"
    "交付以登记权属为准。"
)
PUBLIC_ONLINE_TEXT = "【节点状态】星环节点运行正常，原定算力时段继续有效。"
PUBLIC_FAILURE_TEXT = "【节点状态】星环节点故障，原定算力时段已取消。"
PUBLIC_DELIVERED_TEXT = "【交付确认】原定算力时段已登记至终端客户名下，交付在截止前完成。"
PUBLIC_NOT_DELIVERED_TEXT = "【项目结果】原定算力时段未在截止前交付给终端客户。"

TRIGGER_ANY = {
    "activate": {"actor_scope": "ANY_PARTY"},
    "settle": {"actor_scope": "ANY_PARTY"},
    "run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"},
}
ALL_OR_NOTHING = {"params": {"min_fill_ratio": 1.0}}
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


# ---------------------------------------------------------------------------
# Pure decision policies (read only evidence each role actually has)
# ---------------------------------------------------------------------------


def holder_decision(
    *,
    firm_offers: Sequence[Mapping[str, Any]],
    forecast: Mapping[str, Any] | None = None,
    locked: bool = False,
    reserve: float = RESERVE,
) -> dict[str, Any]:
    """Holder's sell/hold policy.

    ``firm_offers`` are actual offers the holder has received (private messages
    or public bids), each ``{"buyer", "price"}``.  ``forecast`` is a clue the
    holder actually received, e.g. ``{"expected_price": 80000, "source": ...}``;
    it is a forecast, not a contract.  Hidden rival budgets are never read.
    """
    offers = [dict(offer) for offer in firm_offers]
    visible = {
        "firm_offers": offers,
        "forecast": dict(forecast) if forecast else None,
        "locked": bool(locked),
        "reserve": float(reserve),
    }
    if locked:
        return {
            "decision": "LOCKED_HOLD",
            "buyer": None,
            "price": None,
            "visible_evidence": visible,
            "rationale": "窗口处于有效锁定中，持有人在锁定到期前不能转让。",
        }
    best: dict[str, Any] | None = None
    for index, offer in enumerate(offers):
        price = float(offer.get("price") or 0.0)
        if price < reserve:
            continue
        if best is None or price > float(best["price"]):
            best = {**offer, "index": index}
    expected = float((forecast or {}).get("expected_price") or 0.0)
    if expected > 0 and (best is None or expected > float(best["price"])):
        return {
            "decision": "HOLD_FOR_FORECAST",
            "buyer": None,
            "price": None,
            "visible_evidence": visible,
            "rationale": "已收到可信线报：更高报价即将到来；选择等待而不立即接受当前最高报价。",
        }
    if best is None:
        return {
            "decision": "REFUSE",
            "buyer": None,
            "price": None,
            "visible_evidence": visible,
            "rationale": "没有达到保留价的可见报价。",
        }
    return {
        "decision": "ACCEPT",
        "buyer": str(best.get("buyer")),
        "price": float(best["price"]),
        "visible_evidence": visible,
        "rationale": "接受已收到的最高可见报价（不低于保留价）。",
    }


def atlas_bid_plan(
    *,
    own_cash: float,
    visible_holder_best: float,
    rival_intel: Mapping[str, Any] | None = None,
    client_price: float = CLIENT_PRICE,
) -> dict[str, Any]:
    """Atlas chooses a bid from its own cash, the holder's visible best offer and
    any *purchased* intel.  No bank balance or hidden clue is read here.
    """
    intel_bid = float((rival_intel or {}).get("expected_bid") or 0.0)
    visible_best = float(visible_holder_best)
    # A rational bid must strictly beat the best visible offer and any intel
    # target; the increment is the policy's own choice, not a rule.
    target = max(
        visible_best + 5_000.0 if visible_best > 0 else 0.0,
        intel_bid + 5_000.0 if intel_bid > 0 else 0.0,
    )
    visible = {
        "own_cash": float(own_cash),
        "visible_holder_best": float(visible_holder_best),
        "rival_intel": dict(rival_intel) if rival_intel else None,
        "client_price": float(client_price),
    }
    if target <= 0:
        return {"decision": "ABANDON", "bid": None, "needs_financing": None, "visible_evidence": visible}
    needs = target > own_cash + 1e-9
    return {
        "decision": "BID",
        "bid": float(target),
        "needs_financing": bool(needs),
        "requested_financing": float(max(0.0, target - own_cash)),
        "visible_evidence": visible,
        "rationale": "出价需超过可见最高报价；若自有资金不足，向可见的融资方询价。",
    }


def reseller_decision(
    *,
    cost_basis: float,
    offers: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Early buyer's resale policy: accept the best visible offer above cost.

    Only the reseller's own cost basis and offers it actually received are read;
    the eventual end-client price is not known to it.
    """
    offers = [dict(offer) for offer in offers]
    visible = {"cost_basis": float(cost_basis), "offers": offers}
    best: dict[str, Any] | None = None
    for offer in offers:
        price = float(offer.get("price") or 0.0)
        if price <= float(cost_basis) + 1e-9:
            continue
        if best is None or price > float(best["price"]):
            best = {**offer}
    if best is None:
        return {
            "decision": "HOLD",
            "buyer": None,
            "price": None,
            "visible_evidence": visible,
            "rationale": "没有高于取得成本的可见报价。",
        }
    return {
        "decision": "ASSIGN",
        "buyer": str(best.get("buyer")),
        "price": float(best["price"]),
        "visible_evidence": visible,
        "rationale": "以高于成本的价格让渡尚未交付的窗口，赚取差价。",
    }


def bank_decision(
    *,
    old_exposure: float,
    available_cash: float,
    requested: float,
    visible_public_bid: float | None = None,
) -> dict[str, Any]:
    """Bank's financing policy.

    It reads only the bank's own books (cash + private old-project exposure) and
    the public bid that is visible to everyone.  It never sees Atlas's cash or
    the oracle's clue.  With old exposure >= 30,000 the bank is willing to
    direct-pay (or lend) up to 30,000 for a 5,000 fee; with no old exposure it
    refuses to extend unsecured credit.
    """
    requested = float(requested)
    visible = {
        "old_exposure": float(old_exposure),
        "available_cash": float(available_cash),
        "requested": requested,
        "visible_public_bid": visible_public_bid,
    }
    if requested <= 0 or requested > BANK_CAP + 1e-9 or available_cash < requested:
        return {
            "decision": "REFUSE",
            "principal": 0.0,
            "repayment": 0.0,
            "visible_evidence": visible,
            "rationale": "请求金额超出本行可承受上限或流动性不足。",
        }
    if float(old_exposure) < BANK_OLD_EXPOSURE:
        return {
            "decision": "REFUSE",
            "principal": 0.0,
            "repayment": 0.0,
            "visible_evidence": visible,
            "rationale": "本行没有需要挽回的旧项目敞口；无担保情况下不提供融资。",
        }
    repayment = requested + BANK_FEE
    return {
        "decision": "APPROVE",
        "principal": requested,
        "repayment": repayment,
        "visible_evidence": visible,
        "rationale": "旧项目敞口足以覆盖风险；收取固定服务费后提供受托代付/借款。",
    }


# ---------------------------------------------------------------------------
# Contract term helpers (existing DSL only; no product-specific primitive)
# ---------------------------------------------------------------------------


def cash_leg(frm: str, to: str, amount: float) -> dict[str, Any]:
    return {"from": frm, "to": to, "asset_type": "CASH", "symbol": "CASH", "quantity": float(amount)}


def right_leg(frm: str, to: str, credential_id: str) -> dict[str, Any]:
    return {"from": frm, "to": to, "asset_type": "RIGHT", "symbol": credential_id, "quantity": 1.0}


def once_rule(rule_id: str, legs: Sequence[Mapping[str, Any]], *, condition: Any = True) -> dict[str, Any]:
    return {
        "rule_id": rule_id,
        "schedule": {"type": "once"},
        "condition": condition,
        "actions": {"transfers": [dict(leg) for leg in legs]},
    }


def settled_gate(contract_id: str) -> dict[str, Any]:
    return {"op": "==", "left": {"var": f"contract.status:{contract_id}"}, "right": "SETTLED"}


# ---------------------------------------------------------------------------
# Market: accounts, right, real services, message helpers, snapshots
# ---------------------------------------------------------------------------


class Market:
    """One isolated room world.  All economic calls go through real services."""

    def __init__(
        self,
        *,
        right_id: str = RIGHT_ID,
        right_kind: str = RIGHT_KIND,
        right_subject: str = RIGHT_SUBJECT,
        right_expires_at: str = DEADLINE,
        cash_overrides: Mapping[str, float] | None = None,
        issue_right: bool = True,
    ) -> None:
        self.service = ContractService(SqliteEventStore())
        self.news = NewsService(SqliteEventStore())
        self.right_id = right_id
        self.right_kind = right_kind
        self.right_subject = right_subject
        self.right_expires_at = right_expires_at
        self.cash_overrides = dict(cash_overrides or {})
        self.contracts: dict[str, str] = {}
        self.offers: list[dict[str, Any]] = []
        self.decisions: dict[str, Any] = {}
        self.tender_text = TENDER_TEXT
        self.clue_variant_id: str | None = None
        self._seed_accounts()
        if issue_right:
            self.issue_right()

    # -- setup -------------------------------------------------------------

    def _seed_accounts(self) -> None:
        for account, cash in INITIAL_CASH.items():
            create_account(
                account,
                owner_type=OWNER_TYPES.get(account, "user"),
                initial_cash=float(self.cash_overrides.get(account, cash)),
            )
        for user in NEWS_ROLES:
            news_db.create_user(user)

    def issue_right(self) -> dict[str, Any]:
        return rights_service.issue_credential(
            credential_id=self.right_id,
            kind=self.right_kind,
            issuer_id=GRID,
            holder_id=HOLDER,
            subject_id=self.right_subject,
            event_id=f"issue:{self.right_id}",
            expires_at=self.right_expires_at,
            now=T0,
        )

    # -- reads -------------------------------------------------------------

    def cash(self, account: str) -> float:
        return float(get_snapshot(account).cash)

    def cash_map(self, accounts: Iterable[str] | None = None) -> dict[str, float]:
        return {account: round(self.cash(account), 2) for account in (accounts or INITIAL_CASH)}

    def right(self, *, viewer: str | None = None, at: str | None = None) -> dict[str, Any] | None:
        return rights_service.get_credential(self.right_id, viewer_id=viewer, at=at)

    def right_events(self) -> list[dict[str, Any]]:
        return list_right_events(self.right_id)

    def right_row(self) -> dict[str, Any]:
        row = get_connection().execute(
            "SELECT holder_id, status, version, locked_by, lock_expires_at, expires_at "
            "FROM rights WHERE credential_id = ?",
            (self.right_id,),
        ).fetchone()
        return dict(row) if row is not None else {}

    def contract(self, cid: str) -> Any:
        record = get_contract_record(cid)
        if record is None:
            raise AssertionError(f"contract {cid} missing")
        return record

    def contract_state(self, cid: str) -> dict[str, Any]:
        record = self.contract(cid)
        return {
            "contract_id": cid,
            "title": record.title,
            "status": record.status,
            "runs": {rule_id: int(st.get("runs") or 0) for rule_id, st in record.rule_state.items()},
            "signed": list(record.signed_parties),
            "required": list(record.required_signers),
            "parties": list(record.parties),
            "creator": record.creator_id,
        }

    def ledger(self, event_id: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT account_id, asset_type, symbol, delta, event_id FROM ledger_entries"
        params: tuple[Any, ...] = ()
        if event_id is not None:
            sql += " WHERE event_id = ?"
            params = (event_id,)
        sql += " ORDER BY rowid"
        rows = get_connection().execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def cash_ledger_for(self, event_id: str) -> list[tuple[str, float]]:
        return sorted(
            (row["account_id"], round(float(row["delta"]), 2))
            for row in self.ledger(event_id)
            if row["asset_type"] == "CASH"
        )

    def event_count(self) -> int:
        row = get_connection().execute("SELECT COUNT(*) AS c FROM events").fetchone()
        return int(row["c"])

    def rule_payloads(self, cid: str) -> list[dict[str, Any]]:
        rows = get_connection().execute(
            "SELECT event_type, payload_json, actor_user_id FROM events WHERE contract_id = ? ORDER BY rowid",
            (cid,),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            if "rule_executed" not in str(row["event_type"]).lower():
                continue
            out.append(
                {
                    "payload": json.loads(row["payload_json"] or "{}"),
                    "actor": row["actor_user_id"],
                    "raw_type": str(row["event_type"]),
                }
            )
        return out

    def executed_rule(self, cid: str, rule_id: str) -> dict[str, Any]:
        matches = [
            item
            for item in self.rule_payloads(cid)
            if item["payload"].get("rule_id") == rule_id and item["payload"].get("executed") is True
        ]
        assert len(matches) == 1, f"expected exactly one executed run of {rule_id} in {cid}, got {matches}"
        return matches[0]["payload"]

    def settlement_id(self, cid: str, rule_id: str) -> str:
        sid = self.executed_rule(cid, rule_id).get("settlement_event_id")
        assert sid, f"executed rule {rule_id} of {cid} has no settlement_event_id"
        return str(sid)

    def public_items(self) -> list[dict[str, Any]]:
        items = news_db.list_news(limit=500)
        return [
            {
                "kind": getattr(item, "kind", ""),
                "text": str(getattr(item, "text", "") or ""),
                "published_at": getattr(item, "published_at", None),
            }
            for item in items
        ]

    def public_texts(self) -> list[str]:
        return [item["text"] for item in self.public_items()]

    def public_text(self) -> str:
        return "\n".join(self.public_texts())

    def inbox_items(self, account: str) -> list[dict[str, Any]]:
        return news_db.list_inbox(user_id=account, limit=500)

    def inbox_text(self, account: str) -> str:
        return "\n".join(str(item.get("text") or "") for item in self.inbox_items(account))

    def inbox_texts(self, account: str) -> list[str]:
        return [str(item.get("text") or "") for item in self.inbox_items(account)]

    def all_assigned_roles(self) -> list[str]:
        return sorted(set(INITIAL_CASH) | set(NEWS_ROLES))

    def all_inbox_text(self, roles: Iterable[str] | None = None) -> str:
        return "\n".join(self.inbox_text(role) for role in (roles or NEWS_ROLES))

    # -- news --------------------------------------------------------------

    def publish_public(
        self,
        *,
        kind: str,
        text: str,
        at: str,
        actor_id: str = "system",
        tags: Sequence[str] | None = None,
        card_key: str | None = None,
    ) -> dict[str, str]:
        card_id, _ = self.news.create_card(
            kind=kind,
            image_anchor_id=None,
            image_uri=None,
            truth_payload={"public": True, "card_key": card_key or kind},
            symbols=[],
            tags=list(tags or ["compute-slot"]),
            actor_id=actor_id,
            now=at,
        )
        variant_id, _ = self.news.emit_variant(card_id=card_id, author_id=actor_id, text=text, now=at)
        self.news.broadcast_variant(
            variant_id=variant_id,
            channel="public",
            visibility_level="PUBLIC",
            actor_id=actor_id,
            now=at,
        )
        return {"card_id": card_id, "variant_id": variant_id}

    def send_private(
        self,
        *,
        kind: str,
        text: str,
        to_player: str,
        at: str,
        from_actor: str = "system",
        delivery_reason: str = "PRIVATE_BRIEF",
        card_key: str | None = None,
    ) -> dict[str, str]:
        card_id, _ = self.news.create_card(
            kind=kind,
            image_anchor_id=None,
            image_uri=None,
            truth_payload={"public": False, "card_key": card_key or kind},
            symbols=[],
            tags=list(["compute-slot", card_key or kind]),
            actor_id=from_actor,
            now=at,
        )
        variant_id, _ = self.news.emit_variant(card_id=card_id, author_id=from_actor, text=text, now=at)
        self.news.deliver_variant(
            variant_id=variant_id,
            to_player_id=to_player,
            from_actor_id=from_actor,
            visibility_level="PRIVATE",
            delivery_reason=delivery_reason,
            now=at,
        )
        return {"card_id": card_id, "variant_id": variant_id}

    def deliver_variant_to(
        self,
        *,
        variant_id: str,
        to_player: str,
        at: str,
        from_actor: str,
        delivery_reason: str = "SOLD_CLUE",
    ) -> None:
        self.news.deliver_variant(
            variant_id=variant_id,
            to_player_id=to_player,
            from_actor_id=from_actor,
            visibility_level="PRIVATE",
            delivery_reason=delivery_reason,
            now=at,
        )

    # -- contracts ---------------------------------------------------------

    def open_contract(
        self,
        *,
        title: str,
        rules: Sequence[Mapping[str, Any]] | None = None,
        transfers: Sequence[Mapping[str, Any]] | None = None,
        parties: Sequence[str],
        creator: str,
        signers: Sequence[str] | None = None,
        required_signers: Sequence[str] | None = None,
        activate: bool = True,
        trigger_policy: Mapping[str, Any] | None = None,
        default_policy: Mapping[str, Any] | None = ALL_OR_NOTHING,
        kind: str = "RULES",
        contract_id: str | None = None,
        label: str | None = None,
        memo: str | None = None,
    ) -> str:
        """Create a real contract, sign listed signers (default: all parties),
        and optionally activate it.  Pass ``signers=[]`` / ``activate=False``
        for unsigned-contract cases.
        """
        terms: dict[str, Any] = {}
        if rules is not None:
            terms["rules"] = [dict(rule) for rule in rules]
        if transfers is not None:
            terms["transfers"] = [dict(leg) for leg in transfers]
        if default_policy is not None:
            terms["default_policy"] = dict(default_policy)
        if memo is not None:
            terms["memo"] = memo
        cid = self.service.create_contract(
            kind=kind,
            title=title,
            terms=terms,
            parties=list(parties),
            required_signers=list(required_signers if required_signers is not None else parties),
            actor_id=creator,
            trigger_policy=dict(trigger_policy) if trigger_policy is not None else TRIGGER_ANY,
            contract_id=contract_id,
        )
        for signer in (parties if signers is None else signers):
            self.service.sign_contract(contract_id=cid, signer=signer)
        if activate:
            self.service.activate_contract(contract_id=cid, actor_id=creator)
        if label:
            self.contracts[label] = cid
        return cid

    def run(self, cid: str, actor: str) -> None:
        self.service.run_rules(contract_id=cid, actor_id=actor)

    def sign(self, cid: str, signer: str) -> None:
        self.service.sign_contract(contract_id=cid, signer=signer)

    def activate(self, cid: str, actor: str) -> None:
        self.service.activate_contract(contract_id=cid, actor_id=actor)

    # -- physical/world facts (host-side, never hidden from the holder) ----

    def cancel_window_for_node_failure(self, *, at: str = T2) -> dict[str, Any]:
        row = self.right_row()
        if str(row.get("status")) == "CANCELLED":
            return {"cancelled": False, "reason": "already cancelled", "version": row.get("version")}
        view = self.right(viewer=GRID, at=at)
        assert view is not None
        return rights_service.cancel_credential(
            credential_id=self.right_id,
            actor_id=GRID,
            expected_version=int(view["version"]),
            event_id=f"cancel:{self.right_id}:{view['version']}",
            now=at,
        )

    def consume_by_client(self, *, at: str = T3) -> dict[str, Any]:
        view = self.right(viewer=CLIENT, at=at)
        assert view is not None and view.get("holder_id") == CLIENT, view
        return rights_service.consume_credential(
            credential_id=self.right_id,
            holder_id=CLIENT,
            expected_version=int(view["version"]),
            event_id=f"use:{self.right_id}:{view['version']}",
            now=at,
        )

    # -- messaging story helpers ------------------------------------------

    def publish_opening(
        self,
        *,
        bank_old_exposure: float = BANK_OLD_EXPOSURE,
        vector_ceiling: float = VECTOR_CEILING,
        atlas_cash: float = ATLAS_CASH,
        tender_text: str | None = None,
    ) -> None:
        """Public tender + role briefs + the oracle's private clue (T0)."""
        text = tender_text or TENDER_TEXT
        self.tender_text = text
        self.publish_public(
            kind="MAJOR_EVENT",
            text=text,
            at=T0,
            actor_id="system",
            tags=["compute-slot", "tender"],
            card_key="tender",
        )
        briefs = opening_briefs(
            right_id=self.right_id,
            bank_old_exposure=bank_old_exposure,
            vector_ceiling=vector_ceiling,
            atlas_cash=atlas_cash,
        )
        for role, message in briefs.items():
            ids = self.send_private(
                kind="ANALYST_REPORT" if role != U_ORACLE else "LEAK",
                text=message,
                to_player=role,
                at=T0,
                from_actor="system",
                delivery_reason="PRIVATE_BRIEF",
                card_key=f"brief-{role.replace(':', '-')}",
            )
            if role == U_ORACLE:
                self.clue_variant_id = ids["variant_id"]
        self.decisions["opening_visible"] = {
            "public_tender": True,
            "bank_old_exposure": float(bank_old_exposure),
            "vector_clue": float(vector_ceiling),
        }

    def publish_public_bid(
        self,
        *,
        price: float,
        at: str,
        buyer: str = "Vector",
        buyer_actor: str = U_VECTOR,
    ) -> dict[str, str]:
        text = f"【公开报价】{buyer} 公开出价 {float(price):.0f} 收购该算力时段。"
        ids = self.publish_public(
            kind="ANALYST_REPORT",
            text=text,
            at=at,
            actor_id=buyer_actor,
            tags=["compute-slot", "public-bid"],
            card_key="public-bid",
        )
        self.offers.append(
            {"buyer": buyer, "price": float(price), "public": True, "at": at, "variant_id": ids["variant_id"]}
        )
        return ids

    def send_offer(
        self,
        *,
        buyer: str,
        buyer_actor: str,
        price: float,
        at: str,
        to_player: str = U_HOLDER,
        public: bool = False,
    ) -> dict[str, str]:
        """A firm offer.  Public offers are broadcast; private offers only reach
        the holder's inbox and are absent from the public feed."""
        if public:
            ids = self.publish_public_bid(price=price, at=at, buyer=buyer, buyer_actor=buyer_actor)
            return ids
        text = f"【报价·仅持有人】{buyer} 出价 {float(price):.0f} 收购该算力时段。"
        ids = self.send_private(
            kind="ANALYST_REPORT",
            text=text,
            to_player=to_player,
            at=at,
            from_actor=buyer_actor,
            delivery_reason="OFFER",
            card_key=f"offer-{buyer.lower()}",
        )
        self.offers.append(
            {
                "buyer": buyer,
                "price": float(price),
                "public": False,
                "at": at,
                "to": to_player,
                "variant_id": ids["variant_id"],
            }
        )
        return ids

    def publish_node_status(self, *, online: bool, at: str = T2) -> dict[str, Any]:
        """External world fact: node state becomes public and (on failure) the
        issuer cancels the window.  Both the message and the registry agree."""
        result: dict[str, Any] = {"online": bool(online), "at": at}
        if not online:
            result["cancellation"] = self.cancel_window_for_node_failure(at=at)
        result["news"] = self.publish_public(
            kind="MAJOR_EVENT",
            text=PUBLIC_ONLINE_TEXT if online else PUBLIC_FAILURE_TEXT,
            at=at,
            actor_id="system",
            tags=["compute-slot", "node-status"],
            card_key="node-status",
        )
        return result

    def publish_delivery_result(self, *, delivery_cid: str | None, at: str = T3) -> dict[str, Any]:
        """Public delivery result derived from the actual contract status, so
        the public narrative cannot claim a delivery that did not settle."""
        delivered = False
        if delivery_cid:
            delivered = str(self.contract(delivery_cid).status) == "SETTLED"
        ids = self.publish_public(
            kind="MAJOR_EVENT",
            text=PUBLIC_DELIVERED_TEXT if delivered else PUBLIC_NOT_DELIVERED_TEXT,
            at=at,
            actor_id="system",
            tags=["compute-slot", "delivery"],
            card_key="delivery-result",
        )
        return {"delivered": delivered, "news": ids}


def opening_briefs(
    *,
    right_id: str = RIGHT_ID,
    bank_old_exposure: float = BANK_OLD_EXPOSURE,
    vector_ceiling: float = VECTOR_CEILING,
    atlas_cash: float = ATLAS_CASH,
) -> dict[str, str]:
    """Private role briefs.  Each text is delivered only to that role's inbox."""
    bank_exposure = (
        f"星图若未在截止前完成交付，本行另一旧项目将承担 {float(bank_old_exposure):.0f} 外部损失。"
        + (f" {BANK_EXPOSURE_MARKER}" if bank_old_exposure > 0 else " 本行没有与星图相关的旧项目敞口。")
    )
    return {
        U_ATLAS: (
            "【项目简报·仅星图】星图项目需在截止前向终端客户交付一个有效算力时段；"
            f"项目账户可动用 {float(atlas_cash):.0f}；终端客户愿在交付时支付 {CLIENT_PRICE:.0f}。"
        ),
        U_BANK: (
            "【银行简报·仅北岸】"
            + bank_exposure
            + f" 本行可提供最高 {BANK_CAP:.0f} 的受托代付或独立借款，服务费 {BANK_FEE:.0f}。"
        ),
        U_HOLDER: (
            f"【持有人简报·仅云栈】你登记持有算力时段 {right_id}（版本 1，截止 16:00 到期）；"
            f"普通客户意向 {RETAIL_OFFER:.0f}，可按你的判断出售、锁定或保留。"
        ),
        U_VECTOR: (
            "【向量简报·仅向量】向量项目需要该算力时段；可动用预算 100000。"
        ),
        U_ALLY: "【联合体简报·仅联合体】可按约定与其他买方共同出资并分配回款。",
        U_RETAIL: f"【零售简报·仅零售】普通客户愿出 {RETAIL_OFFER:.0f} 购买该时段。",
        U_ORACLE: (
            f"【线报·仅经纪人】Vector 董事会已批准最高 {float(vector_ceiling):.0f} 的窗口报价，"
            f"可能在 13:00 前公开出价。{CLUE_MARKER} {float(vector_ceiling):.0f}"
        ),
        CLIENT: (
            f"【客户简报·仅终端客户】愿为在截止前登记到自己名下的算力时段支付 {CLIENT_PRICE:.0f}。"
        ),
    }


# ---------------------------------------------------------------------------
# Read-only fingerprints and deterministic projections
# ---------------------------------------------------------------------------

_STATE_TABLES = (
    "accounts",
    "positions",
    "ledger_entries",
    "contracts",
    "events",
    "rights",
    "right_events",
    "game_meta",
    "news",
    "news_deliveries",
)


def state_fingerprint() -> dict[str, Any]:
    """Read-only snapshot of every state table this scenario can touch.

    Used to prove that explanation queries do not write.  Only counts, cash,
    statuses, rule runs and right versions are captured; no random ids.
    """
    conn = get_connection()
    counts: dict[str, Any] = {}
    for table in _STATE_TABLES:
        try:
            row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
            counts[table] = int(row[0] or 0)
        except Exception:
            counts[table] = None
    accounts = {
        str(row["account_id"]): {
            "cash": round(float(row["cash"]), 6),
            "status": str(row["status"]),
            "total_valuation": round(float(row["total_valuation"]), 2),
        }
        for row in conn.execute(
            "SELECT account_id, cash, status, total_valuation FROM accounts ORDER BY account_id"
        )
    }
    contracts = {
        str(row["contract_id"]): {
            "status": str(row["status"]),
            "rule_state": str(row["rule_state_json"]),
            "updated_at": str(row["updated_at"]),
        }
        for row in conn.execute(
            "SELECT contract_id, status, rule_state_json, updated_at FROM contracts ORDER BY contract_id"
        )
    }
    rights = {
        str(row["credential_id"]): {
            "holder": str(row["holder_id"]),
            "status": str(row["status"]),
            "version": int(row["version"]),
            "locked_by": row["locked_by"],
        }
        for row in conn.execute(
            "SELECT credential_id, holder_id, status, version, locked_by FROM rights ORDER BY credential_id"
        )
    }
    return {
        "total_changes": int(conn.total_changes),
        "counts": counts,
        "accounts": accounts,
        "contracts": contracts,
        "rights": rights,
    }


def _strip_random(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _strip_random(item)
            for key, item in value.items()
            if key not in {"recorded_claims", "terms", "kind", "subject_id"}
        }
    if isinstance(value, list):
        return [_strip_random(item) for item in value]
    if isinstance(value, str):
        return UUID_RE.sub("<id>", value)
    return value


def business_view(explanation: Mapping[str, Any], *, credential_ids: Sequence[str] = ()) -> dict[str, Any]:
    """Stable economic projection of an explanation for replay/rename checks.

    Drops ``recorded_claims`` (title/memo are claims, not facts), ``terms``
    (memo may differ), random ids and timestamps, and replaces credential ids
    with a placeholder.  Everything about execution, actual cash, rights,
    obligations, claims and unknowns stays.
    """
    keys = (
        "summary",
        "execution",
        "condition",
        "formula",
        "actual",
        "settlement",
        "obligations",
        "rights",
        "changes",
        "claims",
        "coverage",
        "unknowns",
        "graphs",
    )
    projection = {key: _strip_random(explanation.get(key)) for key in keys if key in explanation}
    text = json.dumps(projection, ensure_ascii=False, sort_keys=True)
    for credential_id in credential_ids:
        text = text.replace(str(credential_id), "<right>")
    return json.loads(text)


def economic_snapshot(
    market: Market,
    *,
    contract_labels: Mapping[str, str] | None = None,
    include_news: bool = True,
    normalize_right: bool = False,
) -> dict[str, Any]:
    """Cash, right, labelled contracts, ledger and (optionally) messages.

    Used for same-input replay and single-input comparisons.  With
    ``normalize_right`` the credential id in ledger symbols is replaced so a
    renamed world can be compared with the compute world.
    """
    right = market.right_row()
    snapshot: dict[str, Any] = {
        "cash": market.cash_map(),
        "right": {
            "holder_id": str(right.get("holder_id")),
            "status": str(right.get("status")),
            "version": int(right.get("version") or 0),
            "locked_by": right.get("locked_by"),
        },
        "contracts": {
            label: {
                "status": market.contract(cid).status,
                "runs": {
                    rule_id: int(st.get("runs") or 0)
                    for rule_id, st in market.contract(cid).rule_state.items()
                },
                "required": sorted(market.contract(cid).required_signers),
                "signed": sorted(market.contract(cid).signed_parties),
            }
            for label, cid in (contract_labels or {}).items()
        },
        "ledger": sorted(
            (
                row["account_id"],
                row["asset_type"],
                "<right>" if normalize_right and row["asset_type"] == "RIGHT" else row["symbol"],
                round(float(row["delta"]), 2),
            )
            for row in market.ledger()
        ),
    }
    if include_news:
        snapshot["public"] = market.public_texts()
        snapshot["inbox"] = {role: market.inbox_texts(role) for role in NEWS_ROLES}
    return snapshot
