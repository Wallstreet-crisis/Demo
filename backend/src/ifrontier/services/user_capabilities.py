from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from ifrontier.infra.sqlite.ledger import AccountSnapshot, get_snapshot
from ifrontier.infra.sqlite.market import get_price_series, list_active_symbols, list_trades
from ifrontier.infra.sqlite.orders import cancel_order, list_open_orders_by_account
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.services.chat import ChatService
from ifrontier.services.news import NewsService
from ifrontier.services.contract_agent import ContractAgent, ContractDraftResult
from ifrontier.services.contracts import ContractService
from ifrontier.services.market_analytics import MarketQuote, get_quote
from ifrontier.services.matching import submit_limit_order, submit_market_order
from ifrontier.services.valuation import AccountValuation, value_account


@dataclass(frozen=True)
class UserCapabilityFacade:
    """用户能力门面：HostingAgent 只能通过本门面访问系统能力。

    约束：
    - 读：只能走用户可见的读接口（此处先复用现有 service 的公开方法）。
    - 写：只能走用户可操作的写接口。

    MVP 版本先提供最小子集，后续可继续扩展，不改 HostingAgent 的调用面。
    """

    user_id: str
    contract_service: ContractService
    contract_agent: ContractAgent
    chat_service: ChatService
    news_service: NewsService | None = None
    event_store: SqliteEventStore | None = None

    # --- Internal: resolve the correct account_id for DB lookups ---

    def _normalized_user_id(self) -> str:
        return str(self.user_id or "").strip().lower()

    def _account_id(self) -> str:
        """Resolve the real DB account_id for this user.

        Bootstrap always creates accounts with a 'user:' prefix.
        Raw user_id accounts only exist if hosting_enable created them (legacy).
        Check 'user:' prefix first; fall back to raw.
        """
        raw = self._normalized_user_id()
        if not raw:
            return raw
        prefixed = f"user:{raw}" if not raw.startswith("user:") else raw
        for candidate in (prefixed, raw):
            try:
                return get_snapshot(candidate).account_id
            except Exception:
                continue
        return raw

    def _actor_id(self) -> str:
        """Canonical identity used by contracts/news for this subject."""
        return self._account_id()

    def _user_ref(self) -> str:
        """Lower-cased subject reference used by chat rows created from user ids."""
        return self._normalized_user_id()

    # --- Read-only observations (user-visible) ---

    def _require_active(self) -> None:
        from ifrontier.services.victory import PlayerStatus, VictoryService

        raw = self._normalized_user_id()
        if not raw:
            raise PermissionError("PLAYER_UNKNOWN: identity missing")
        account_id = self._account_id()
        try:
            get_snapshot(account_id)
        except ValueError as exc:
            raise PermissionError(f"PLAYER_UNKNOWN: no account for {raw}") from exc
        result = VictoryService().update_player_settlement(account_id)
        if result["status"] != PlayerStatus.ACTIVE:
            raise PermissionError(f"PLAYER_{result['status']}: read-only account")

    def get_account_snapshot(self) -> AccountSnapshot:
        return get_snapshot(self._account_id())

    def get_account_valuation(self) -> AccountValuation:
        return value_account(account_id=self._account_id())

    def get_market_quote(self, *, symbol: str) -> MarketQuote:
        return get_quote(str(symbol))

    def get_market_series(self, *, symbol: str, limit: int = 200) -> List[float]:
        return get_price_series(symbol=str(symbol), limit=int(limit))

    def list_market_active_symbols(self, *, limit: int = 20) -> List[str]:
        return list_active_symbols(limit=int(limit))

    def get_recent_trades(self, *, symbol: str, limit: int = 20):
        """获取某标的最近的成交记录。"""
        return list_trades(symbol=str(symbol), limit=int(limit))

    def get_recent_public_messages(self, *, limit: int = 10):
        return self.chat_service.list_public_messages(limit=int(limit), before=None)

    def get_recent_private_messages(self, *, limit: int = 10):
        """获取用户所有线程中的最新私聊消息（跨线程聚合）。"""
        threads = self.chat_service.list_threads(user_id=self._user_ref(), limit=50)
        all_msgs = []
        for t in threads:
            thread_id = t.thread_id
            msgs = self.chat_service.list_pm_messages(thread_id=thread_id, limit=limit, before=None)
            all_msgs.extend(msgs)
        # 按时间倒序排序并限制数量
        all_msgs.sort(key=lambda m: getattr(m, 'created_at', '') or '', reverse=True)
        return all_msgs[:limit]

    # --- Chat ---

    def send_public_message(
        self,
        *,
        message_type: str,
        content: str = "",
        payload: Optional[Dict[str, Any]] = None,
        anonymous: bool = False,
        alias: str | None = None,
    ):
        return self.chat_service.send_public_message(
            sender_id=self._user_ref(),
            message_type=message_type,
            content=content,
            payload=payload,
            anonymous=bool(anonymous),
            alias=alias,
        )

    def send_pm_message(
        self,
        *,
        thread_id: str,
        message_type: str,
        content: str = "",
        payload: Optional[Dict[str, Any]] = None,
        anonymous: bool = False,
        alias: str | None = None,
    ):
        return self.chat_service.send_pm_message(
            thread_id=thread_id,
            sender_id=self._user_ref(),
            message_type=message_type,
            content=content,
            payload=payload,
            anonymous=bool(anonymous),
            alias=alias,
        )

    def list_threads(self, *, limit: int = 200):
        return self.chat_service.list_threads(user_id=self._user_ref(), limit=limit)

    def list_public_messages(self, *, limit: int = 50, before: str | None = None):
        return self.chat_service.list_public_messages(limit=limit, before=before)

    def list_pm_messages(self, *, thread_id: str, limit: int = 50, before: str | None = None):
        return self.chat_service.list_pm_messages(thread_id=thread_id, limit=limit, before=before)

    def list_my_contracts(self, *, limit: int = 50):
        """获取与我相关的合约。"""
        return self.contract_service.list_contracts(player_id=self._actor_id(), limit=limit)

    # --- Contract agent (draft) ---

    def draft_contract(self, *, natural_language: str) -> ContractDraftResult:
        return self.contract_agent.draft(actor_id=self._actor_id(), natural_language=natural_language)

    # --- Contracts ---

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
        trigger_policy: Dict[str, Any] | None = None,
    ) -> str:
        self._require_active()
        return self.contract_service.create_contract(
            kind=kind,
            title=title,
            terms=terms,
            parties=parties,
            required_signers=required_signers,
            participation_mode=participation_mode,
            invited_parties=invited_parties,
            trigger_policy=trigger_policy,
            actor_id=self._actor_id(),
        )

    def sign_contract(self, *, contract_id: str) -> str:
        self._require_active()
        status = self.contract_service.sign_contract(contract_id=contract_id, signer=self._actor_id())
        return status.value

    def activate_contract(self, *, contract_id: str) -> None:
        self._require_active()
        self.contract_service.activate_contract(contract_id=contract_id, actor_id=self._actor_id())

    def join_contract(self, *, contract_id: str) -> None:
        self._require_active()
        self.contract_service.join_contract(contract_id=contract_id, joiner=self._actor_id())

    def create_proposal(self, *, contract_id: str, proposal_type: str, details: Dict[str, Any]) -> str:
        self._require_active()
        return self.contract_service.create_proposal(
            contract_id=contract_id,
            proposal_type=proposal_type,
            proposer=self._actor_id(),
            details=details,
        )

    def approve_proposal(self, *, contract_id: str, proposal_id: str) -> Dict[str, Any]:
        self._require_active()
        return self.contract_service.approve_proposal(
            contract_id=contract_id,
            proposal_id=proposal_id,
            approver=self._actor_id(),
        )

    # --- Trading ---

    def submit_limit_order(self, *, symbol: str, side: str, price: float, quantity: float):
        self._require_active()
        return submit_limit_order(
            account_id=self._account_id(),
            symbol=symbol,
            side=side,
            price=float(price),
            quantity=float(quantity),
        )

    def submit_market_order(self, *, symbol: str, side: str, quantity: float):
        self._require_active()
        return submit_market_order(
            account_id=self._account_id(),
            symbol=symbol,
            side=side,
            quantity=float(quantity),
        )

    # --- Order management (missing but critical for AI) ---

    def cancel_limit_order(self, *, order_id: str):
        self._require_active()
        cancel_order(order_id=order_id, account_id=self._account_id())

    def list_my_open_orders(self, *, symbol: str | None = None, limit: int = 50):
        return list_open_orders_by_account(self._account_id(), symbol=symbol, limit=limit)

    # --- News intelligence (missing but critical for AI) ---

    def get_news_inbox(self, *, limit: int = 20):
        # Deliveries can target either the raw player id or the prefixed
        # account id (bootstrap registers both).  Read only this subject's
        # identities, never another player's inbox.
        identities = []
        for candidate in (self._user_ref(), self._account_id()):
            if candidate and candidate not in identities:
                identities.append(candidate)
        items = []
        seen = set()
        for ident in identities:
            for item in news_db.list_user_inbox_news(ident, limit=limit):
                key = (item.get("delivered_at"), item.get("text"))
                if key in seen:
                    continue
                seen.add(key)
                items.append(item)
        items.sort(key=lambda item: str(item.get("delivered_at") or ""), reverse=True)
        return items[:limit]

    def get_news_public_feed(self, *, limit: int = 20):
        return news_db.list_news(limit=limit)

    # --- News write operations (requires news_service to be injected) ---

    def create_news_card(
        self,
        *,
        kind: str,
        text: str = "",
        symbols: list[str] | None = None,
        truth_payload: dict | None = None,
    ):
        self._require_active()
        if self.news_service is None:
            raise RuntimeError("news_service not available on this facade instance")
        card_id, _ = self.news_service.create_card(
            actor_id=self._account_id(),
            kind=kind,
            image_anchor_id=None,
            image_uri=None,
            truth_payload=truth_payload or {},
            symbols=symbols or [],
            tags=[],
        )
        if str(text or "").strip():
            from ifrontier.services.news_mutation import emit_variant_authorized

            outcome = emit_variant_authorized(
                self.news_service,
                card_id=card_id,
                author_id=self._account_id(),
                text=text,
                parent_variant_id=None,
            )
            outcome.pop("event_json", None)
        return card_id

    def emit_news_variant(self, *, card_id: str, text: str):
        self._require_active()
        if self.news_service is None:
            raise RuntimeError("news_service not available on this facade instance")
        from ifrontier.services.news_mutation import emit_variant_authorized

        outcome = emit_variant_authorized(
            self.news_service,
            card_id=card_id,
            author_id=self._account_id(),
            text=text,
            parent_variant_id=None,
        )
        outcome.pop("event_json", None)
        return outcome

    def propagate_news(self, *, variant_id: str, limit: int = 10):
        self._require_active()
        if self.news_service is None:
            raise RuntimeError("news_service not available on this facade instance")
        events = self.news_service.propagate_to_followers(
            variant_id=variant_id,
            from_actor_id=self._account_id(),
            visibility_level="NORMAL",
            limit=limit,
        )
        return {"variant_id": variant_id, "delivered": len(events)}

    def broadcast_news(self, *, variant_id: str, channel: str = "GLOBAL"):
        self._require_active()
        if self.news_service is None:
            raise RuntimeError("news_service not available on this facade instance")
        delivered, event = self.news_service.broadcast_variant(
            variant_id=variant_id,
            actor_id=self._account_id(),
            channel=channel,
            visibility_level="NORMAL",
        )
        return {
            "variant_id": variant_id,
            "delivered": int(delivered),
            "event_id": str(event.event_id),
            "correlation_id": str(event.correlation_id) if event.correlation_id else None,
        }
