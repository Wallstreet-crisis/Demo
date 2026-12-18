"""P1.5 intelligence inventory and special rights.

A holding is created by :class:`NewsMarketService` purchase and represented by
one ``news_inventory_instances`` row referencing the existing news card and
variant.  This service owns every post-purchase operation:

* independent inventory reads (not the 50-item inbox window), including
  MANUAL holdings that have not delivered their text yet;
* explicit activation of MANUAL holdings (server-authored text, delivery and a
  previously deferred single-use world-intervention credential);
* resale: atomic cash swap (existing ledger), card ownership move through
  ``NewsService.transfer_ownership`` and credential transfer through the
  existing ``rights`` registry;
* destroy/consume: single-use intervention is consumed through ``rights``
  exactly once and leaves a traceable stub; resale stops working afterwards;
* verify/disclose: holder-only checks governed by the holding's rights, never
  granting new rights to a copied text;
* receipt/event reads for audit.

News text is never duplicated into the new tables.  The inventory row stores
IDs, lifecycle state, rights and hashes; text reads come from the existing
``news`` variant, and only to the current owner.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence
from uuid import uuid4

from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import news_market as market_db
from ifrontier.infra.sqlite.db import get_connection, is_transaction_active, transaction
from ifrontier.infra.sqlite.ledger import spend_cash
from ifrontier.services import rights as rights_service
from ifrontier.services import world_intervention
from ifrontier.services.news import NewsService
from ifrontier.services.news_market import (
    INTERVENTION_CREDENTIAL_KIND,
    MarketError,
    atomic_market_write,
    effective_rights,
    ensure_actor_can_act,
    format_text,
    iso_utc,
    json_load,
    norm_actor,
    now_dt,
    sha256_text,
)
from ifrontier.services.rights import RightConflictError, RightError, RightUnavailableError, RightVersionError

RIGHT_ERROR_CODES = {
    "credential not found": ("CREDENTIAL_NOT_FOUND", 409),
    "credential is USED": ("CREDENTIAL_ALREADY_USED", 409),
    "credential is CANCELLED": ("CREDENTIAL_CANCELLED", 409),
    "credential is EXPIRED": ("CREDENTIAL_EXPIRED", 409),
    "credential is LOCKED": ("CREDENTIAL_LOCKED", 409),
    "actor/holder mismatch": ("HOLDER_MISMATCH", 409),
    "holder mismatch": ("HOLDER_MISMATCH", 409),
    "credential version changed": ("CREDENTIAL_VERSION_CHANGED", 409),
}


def _map_right_error(exc: RightError) -> MarketError:
    text = str(exc)
    for needle, (code, status) in RIGHT_ERROR_CODES.items():
        if needle in text:
            return MarketError(code, text, status_code=status)
    return MarketError("RIGHT_ERROR", text, status_code=409)


class NewsInventoryService:
    """Post-purchase holdings, activation, resale, consumption and disclosure."""

    def __init__(
        self,
        news_service: NewsService,
        *,
        event_store: Any = None,
        world_hook: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    ) -> None:
        self._news = news_service
        self._event_store = event_store
        self._world_hook = world_hook

    def ensure_schema(self) -> None:
        market_db.ensure_news_market_schema()

    # -- views ------------------------------------------------------------
    def _variant_text(self, variant_id: Optional[str]) -> Optional[str]:
        if not variant_id:
            return None
        row = news_db.get_variant(str(variant_id))
        if row is None:
            return None
        return str(row.get("text") or "")

    def _events_for(self, instance_id: str) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for row in market_db.list_inventory_events(instance_id):
            payload = json_load(row.get("payload_json"), {})
            out.append(
                {
                    "event_id": row.get("event_id"),
                    "event_type": row.get("event_type"),
                    "actor_id": row.get("actor_id"),
                    "from_owner_id": row.get("from_owner_id"),
                    "to_owner_id": row.get("to_owner_id"),
                    "occurred_at": row.get("occurred_at"),
                    "receipt_id": row.get("receipt_id"),
                    "payload": payload,
                }
            )
        return out

    def _is_historical_party(self, actor: str, instance_id: str) -> bool:
        for row in market_db.list_inventory_events(instance_id):
            if actor in {
                str(row.get("actor_id") or ""),
                str(row.get("from_owner_id") or ""),
                str(row.get("to_owner_id") or ""),
            }:
                return True
        return False

    def _instance_view(
        self,
        row: Mapping[str, Any],
        *,
        viewer: str,
        include_text: bool = True,
        history_only: bool = False,
    ) -> Dict[str, Any]:
        owner_id = str(row.get("owner_id") or "")
        owned = (not history_only) and owner_id == viewer
        variant_id = row.get("variant_id")
        text = self._variant_text(str(variant_id)) if (owned and include_text and variant_id) else None
        metadata = json_load(row.get("metadata_json"), {})
        if history_only:
            rights = {
                "hold": False,
                "resale": False,
                "cite": False,
                "verify": False,
                "disclose": False,
                "intervene": False,
                "activate": False,
                "intervention_kind": row.get("intervention_kind"),
            }
        else:
            rights = effective_rights(row)
        resale_allowed = bool(owned and rights.get("resale"))
        activate_allowed = bool(owned and rights.get("activate") and row.get("status") == "HELD")
        intervene_allowed = bool(owned and rights.get("intervene") and row.get("status") == "ACTIVE" and row.get("credential_id"))
        delivered_text_hash = metadata.get("delivered_text_hash")
        if owned and text is not None:
            delivered_text_hash = sha256_text(text)
        citation = None
        if owned and rights.get("cite") and variant_id:
            citation = {
                "instance_id": str(row.get("instance_id")),
                "card_id": str(row.get("card_id")),
                "variant_id": str(variant_id),
                "content_hash": row.get("content_hash"),
                "delivered_text_hash": delivered_text_hash,
            }
        view: Dict[str, Any] = {
            "instance_id": str(row.get("instance_id")),
            "card_id": str(row.get("card_id")),
            "variant_id": variant_id,
            "kind": row.get("kind"),
            "blueprint_id": row.get("blueprint_id"),
            "source": row.get("source"),
            "offer_id": row.get("offer_id"),
            "shelf_item_id": row.get("shelf_item_id"),
            "purchase_id": row.get("purchase_id"),
            "chain_id": row.get("chain_id"),
            "delivery_mode": row.get("delivery_mode"),
            "status": row.get("status"),
            "delivery_state": row.get("delivery_state"),
            "chain": metadata.get("chain"),
            "owner_id": owner_id,
            "owned": owned,
            "history_only": bool(history_only),
            "held": bool(owned and row.get("status") in {"HELD", "ACTIVE"}),
            "has_text": bool(owned and variant_id and text is not None),
            "text": text,
            "content_hash": row.get("content_hash"),
            "delivered_text_hash": delivered_text_hash,
            "rights": rights,
            "permissions": rights,
            "resale_allowed": resale_allowed,
            "activate_allowed": activate_allowed,
            "intervene_allowed": intervene_allowed,
            "credential_id": row.get("credential_id"),
            "intervention_kind": row.get("intervention_kind"),
            "action": (
                {"kind": row.get("intervention_kind"), "single_use": True, "available": intervene_allowed}
                if row.get("intervention_kind")
                else None
            ),
            "citation": citation,
            "receipt_id": row.get("receipt_id"),
            "last_receipt_id": row.get("last_receipt_id"),
            "acquired_at": row.get("acquired_at"),
            "updated_at": row.get("updated_at"),
            "activated_at": row.get("activated_at"),
            "transferred_at": row.get("transferred_at"),
            "consumed_at": row.get("consumed_at"),
            "destroyed_at": row.get("destroyed_at"),
            "metadata": {
                "symbols": list(metadata.get("symbols") or []),
                "content_hash": metadata.get("content_hash"),
                "delivered_text_hash": metadata.get("delivered_text_hash"),
                "offer_price_version": metadata.get("offer_price_version"),
                "shelf_item_id": metadata.get("shelf_item_id"),
                "pending_intervention": bool(metadata.get("pending_intervention")),
                "chain": metadata.get("chain"),
                "origin": row.get("origin"),
            },
        }
        return view

    def _require_owned(self, actor: str, instance_id: str) -> Dict[str, Any]:
        row = market_db.get_instance(str(instance_id))
        if row is None or norm_actor(row.get("owner_id")) != actor:
            raise MarketError("INSTANCE_NOT_FOUND", "holding not found or not accessible", status_code=404)
        return row

    # -- reads ------------------------------------------------------------
    def list_holdings(
        self,
        actor: str,
        *,
        status: Optional[str] = None,
        include_history: bool = False,
    ) -> Dict[str, Any]:
        self.ensure_schema()
        player = norm_actor(actor)
        rows = market_db.list_instances_by_owner(player)
        status_filter = str(status or "").strip().upper() or None
        items: List[Dict[str, Any]] = []
        for row in rows:
            if status_filter and str(row.get("status") or "").upper() != status_filter:
                continue
            items.append(self._instance_view(row, viewer=player))
        history: List[Dict[str, Any]] = []
        if include_history:
            seen = {str(v["instance_id"]) for v in items}
            for event in market_db.list_inventory_events_for_actor(player):
                instance_id = str(event.get("instance_id") or "")
                if instance_id in seen:
                    continue
                row = market_db.get_instance(instance_id)
                if row is None:
                    continue
                seen.add(instance_id)
                history.append(self._instance_view(row, viewer=player, include_text=False, history_only=True))
        result: Dict[str, Any] = {
            "items": items,
            "count": len(items),
            "window_independent": True,
            "query": {"status": status_filter, "limit_applied": False},
        }
        if include_history:
            result["history"] = history
        return result

    def get_instance(self, actor: str, instance_id: str) -> Dict[str, Any]:
        self.ensure_schema()
        player = norm_actor(actor)
        row = market_db.get_instance(str(instance_id))
        if row is None:
            raise MarketError("INSTANCE_NOT_FOUND", "holding not found or not accessible", status_code=404)
        if norm_actor(row.get("owner_id")) == player:
            return self._instance_view(row, viewer=player)
        if self._is_historical_party(player, str(instance_id)):
            view = self._instance_view(row, viewer=player, include_text=False, history_only=True)
            view["read_history_preserved"] = True
            return view
        raise MarketError("INSTANCE_NOT_FOUND", "holding not found or not accessible", status_code=404)

    def list_instance_events(self, actor: str, instance_id: str) -> Dict[str, Any]:
        self.ensure_schema()
        player = norm_actor(actor)
        row = market_db.get_instance(str(instance_id))
        if row is None:
            raise MarketError("INSTANCE_NOT_FOUND", "holding not found or not accessible", status_code=404)
        if norm_actor(row.get("owner_id")) != player and not self._is_historical_party(player, str(instance_id)):
            raise MarketError("INSTANCE_NOT_FOUND", "holding not found or not accessible", status_code=404)
        events = self._events_for(str(instance_id))
        return {"instance_id": str(instance_id), "events": events, "count": len(events)}

    def list_history(self, actor: str) -> Dict[str, Any]:
        self.ensure_schema()
        player = norm_actor(actor)
        events: List[Dict[str, Any]] = []
        for row in market_db.list_inventory_events_for_actor(player):
            instance_id = str(row.get("instance_id") or "")
            instance = market_db.get_instance(instance_id)
            events.append(
                {
                    "event_id": row.get("event_id"),
                    "instance_id": instance_id,
                    "event_type": row.get("event_type"),
                    "actor_id": row.get("actor_id"),
                    "from_owner_id": row.get("from_owner_id"),
                    "to_owner_id": row.get("to_owner_id"),
                    "occurred_at": row.get("occurred_at"),
                    "receipt_id": row.get("receipt_id"),
                    "payload": json_load(row.get("payload_json"), {}),
                    "current_owner_id": (instance or {}).get("owner_id"),
                    "current_status": (instance or {}).get("status"),
                    "owned_now": bool(instance and norm_actor(instance.get("owner_id")) == player),
                }
            )
        return {"events": events, "count": len(events)}

    def get_receipt(self, actor: str, receipt_id: str) -> Dict[str, Any]:
        self.ensure_schema()
        player = norm_actor(actor)
        row = market_db.get_receipt(str(receipt_id))
        if row is None:
            raise MarketError("RECEIPT_NOT_FOUND", "receipt not found or not accessible", status_code=404)
        payload = json_load(row.get("payload_json"), {})
        parties = {
            norm_actor(row.get("actor_id")),
            norm_actor(payload.get("buyer_user_id")),
            norm_actor(payload.get("from_user_id")),
            norm_actor(payload.get("to_user_id")),
            norm_actor(payload.get("seller_user_id")),
            norm_actor(payload.get("new_owner_id")),
            norm_actor(payload.get("owner_id")),
        }
        parties.discard("")
        if player not in parties:
            raise MarketError("RECEIPT_NOT_FOUND", "receipt not found or not accessible", status_code=404)
        return {
            "receipt_id": str(row.get("receipt_id")),
            "receipt_type": row.get("receipt_type"),
            "actor_id": row.get("actor_id"),
            "subject_id": row.get("subject_id"),
            "offer_id": row.get("offer_id"),
            "instance_id": row.get("instance_id"),
            "card_id": row.get("card_id"),
            "correlation_id": row.get("correlation_id"),
            "created_at": row.get("created_at"),
            "payload": payload,
            "verified": True,
        }

    def verify(self, actor: str, instance_id: str) -> Dict[str, Any]:
        """Return a holder-only verification snapshot; never grants rights."""
        self.ensure_schema()
        player = norm_actor(actor)
        row = self._require_owned(player, str(instance_id))
        rights = effective_rights(row)
        if not rights.get("verify"):
            raise MarketError("VERIFY_NOT_ALLOWED", "holding has no verification right", status_code=403)
        variant_id = row.get("variant_id")
        variant = news_db.get_variant(str(variant_id)) if variant_id else None
        card = news_db.get_main_card(str(row.get("card_id")))
        text = str(variant.get("text") or "") if variant is not None else None
        text_hash = sha256_text(text) if text is not None else None
        owner = news_db.get_card_owner(str(row.get("card_id")))
        ownership_matches = bool(owner is not None and norm_actor(owner) == player)
        verified = bool(card is not None and (variant_id is None or variant is not None) and ownership_matches)
        citation = None
        if rights.get("cite") and variant is not None:
            citation = {
                "instance_id": str(row.get("instance_id")),
                "card_id": str(row.get("card_id")),
                "variant_id": str(variant_id),
                "content_hash": row.get("content_hash"),
                "delivered_text_hash": text_hash,
                "owner_id": player,
            }
        return {
            "verified": verified,
            "instance_id": str(row.get("instance_id")),
            "card_id": str(row.get("card_id")),
            "variant_id": variant_id,
            "status": row.get("status"),
            "delivery_mode": row.get("delivery_mode"),
            "owner_id": row.get("owner_id"),
            "content_hash": row.get("content_hash"),
            "delivered_text_hash": text_hash,
            "card_present": card is not None,
            "variant_present": variant is not None,
            "ownership_matches": ownership_matches,
            "rights": rights,
            "citation": citation,
            "verification": {
                "verified": verified,
                "holder": player,
                "card_id": str(row.get("card_id")),
                "variant_id": variant_id,
                "content_hash": row.get("content_hash"),
                "delivered_text_hash": text_hash,
                "checked_at": iso_utc(now_dt()),
            },
            "receipt_id": row.get("receipt_id"),
            "last_receipt_id": row.get("last_receipt_id"),
        }

    # -- activation (MANUAL) ---------------------------------------------
    def activate(
        self,
        actor: str,
        instance_id: str,
        *,
        text: Optional[str] = None,
        request_key: Optional[str] = None,
        broadcast_sink: Optional[List[Any]] = None,
        now: datetime | str | None = None,
    ) -> Dict[str, Any]:
        self.ensure_schema()
        player = norm_actor(actor)
        now_value = now_dt(now)
        now_iso = iso_utc(now_value)
        events: List[Any] = []
        with atomic_market_write():
            row = self._require_owned(player, str(instance_id))
            if str(row.get("delivery_mode") or "").upper() != "MANUAL":
                raise MarketError("NOT_MANUAL", "only MANUAL holdings activate", status_code=409)
            status = str(row.get("status") or "")
            if status == "CONSUMED":
                raise MarketError("INSTANCE_ALREADY_CONSUMED", "holding was already consumed", status_code=409)
            if status == "DESTROYED":
                raise MarketError("INSTANCE_DESTROYED", "holding was destroyed", status_code=409)
            if status == "ACTIVE" or row.get("variant_id"):
                raise MarketError("ALREADY_ACTIVATED", "holding is already active", status_code=409)
            if status != "HELD":
                raise MarketError("INSTANCE_NOT_ACTIVE", f"holding is {status}", status_code=409)
            rights = effective_rights(row)
            base = json_load(row.get("rights_json"), {})
            if not bool(base.get("activate", True)):
                raise MarketError("ACTIVATION_NOT_ALLOWED", "holding has no activation right", status_code=403)
            offer = market_db.get_offer(str(row.get("offer_id")))
            if offer is None:
                raise MarketError("OFFER_NOT_FOUND", "offering content is no longer available", status_code=409)
            content = json_load(offer.get("content_json"), {})
            metadata = json_load(row.get("metadata_json"), {})
            allow_holder_text = bool(content.get("allow_holder_text", False))
            if text is not None and str(text).strip() and not allow_holder_text:
                raise MarketError(
                    "CONTENT_OVERRIDE_NOT_ALLOWED",
                    "activation text is server-authored for this holding",
                    status_code=400,
                )
            symbols = list(metadata.get("symbols") or [])
            if text is not None and str(text).strip() and allow_holder_text:
                delivered_text = str(text)
            else:
                delivered_text = format_text(
                    str(content.get("text_template") or content.get("description") or ""),
                    symbols,
                )
            card_id = str(row.get("card_id"))
            variant_id, variant_event = self._news.emit_variant(
                card_id=card_id,
                author_id=player,
                text=delivered_text,
                parent_variant_id=None,
                influence_cost=0.0,
                risk_roll=None,
                correlation_id=uuid4(),
                now=now_value,
            )
            events.append(variant_event)
            delivery_id, delivery_event = self._news.deliver_variant(
                variant_id=variant_id,
                to_player_id=player,
                from_actor_id=player,
                visibility_level="NORMAL",
                delivery_reason="MANUAL_ACTIVATION",
                correlation_id=uuid4(),
                now=now_value,
            )
            events.append(delivery_event)

            credential_id = row.get("credential_id")
            issued_credential = None
            if base.get("intervene") and base.get("intervention_kind") and not credential_id:
                credential_id = f"wi:{row['instance_id']}"
                try:
                    issued_credential = rights_service.issue_credential(
                        credential_id=credential_id,
                        kind=INTERVENTION_CREDENTIAL_KIND,
                        issuer_id="system",
                        holder_id=player,
                        subject_id=str(row["instance_id"]),
                        event_id=f"market:activation:{row['instance_id']}",
                        actor_id="system",
                        metadata={
                            "instance_id": str(row["instance_id"]),
                            "card_id": card_id,
                            "offer_id": str(row.get("offer_id") or ""),
                            "intervention_kind": base.get("intervention_kind"),
                        },
                        now=now_value,
                    )
                except (RightError, RightConflictError) as exc:
                    raise _map_right_error(exc) from exc

            receipt_id = f"rcpt:{uuid4()}"
            delivered_text_hash = sha256_text(delivered_text)
            metadata["delivered_text_hash"] = delivered_text_hash
            metadata["pending_intervention"] = False
            updated = market_db.update_instance(
                str(row["instance_id"]),
                status="ACTIVE",
                variant_id=variant_id,
                delivery_state="DELIVERED",
                activated_at=now_iso,
                updated_at=now_iso,
                credential_id=credential_id,
                receipt_id=row.get("receipt_id") or receipt_id,
                last_receipt_id=receipt_id,
                metadata_json=metadata,
            )
            effective = effective_rights(updated or row)
            receipt_payload = {
                "receipt_id": receipt_id,
                "instance_id": str(row["instance_id"]),
                "card_id": card_id,
                "variant_id": variant_id,
                "delivery_id": delivery_id,
                "offer_id": row.get("offer_id"),
                "delivery_mode": "MANUAL",
                "activated_at": now_iso,
                "content_hash": row.get("content_hash"),
                "delivered_text_hash": delivered_text_hash,
                "ownership": {"card_id": card_id, "owner_id": player},
                "rights": effective,
                "credential_id": credential_id,
                "intervention_kind": base.get("intervention_kind"),
                "credential_event": (issued_credential or {}).get("event_id"),
            }
            market_db.insert_receipt(
                receipt_type="ACTIVATION",
                actor_id=player,
                subject_id=str(row["instance_id"]),
                offer_id=str(row.get("offer_id") or ""),
                instance_id=str(row["instance_id"]),
                card_id=card_id,
                correlation_id=None,
                payload=receipt_payload,
                created_at=now_iso,
                receipt_id=receipt_id,
            )
            market_db.insert_inventory_event(
                instance_id=str(row["instance_id"]),
                event_type="ACTIVATED",
                actor_id=player,
                from_owner_id=player,
                to_owner_id=player,
                occurred_at=now_iso,
                receipt_id=receipt_id,
                payload={
                    "variant_id": variant_id,
                    "delivery_id": delivery_id,
                    "delivered_text_hash": delivered_text_hash,
                    "credential_id": credential_id,
                    "credential_event": (issued_credential or {}).get("event_id"),
                    "rights": effective,
                },
            )
            if broadcast_sink is not None:
                broadcast_sink.extend(events)
            view = self._instance_view(market_db.get_instance(str(row["instance_id"])) or updated or row, viewer=player)
            return {
                "instance": view,
                "instance_id": str(row["instance_id"]),
                "card_id": card_id,
                "variant_id": variant_id,
                "delivery_id": delivery_id,
                "event_id": variant_event.event_id,
                "correlation_id": variant_event.correlation_id,
                "delivery_reason": "MANUAL_ACTIVATION",
                "status": "ACTIVE",
                "delivery_mode": "MANUAL",
                "text": delivered_text,
                "delivered_text_hash": delivered_text_hash,
                "content_hash": row.get("content_hash"),
                "rights": effective,
                "permissions": effective,
                "credential_id": credential_id,
                "intervention_kind": base.get("intervention_kind"),
                "receipt_id": receipt_id,
                "receipt": receipt_payload,
            }

    # -- resale / transfer ------------------------------------------------
    def transfer(
        self,
        actor: str,
        instance_id: str,
        to_user_id: str,
        *,
        price_cash: float = 0.0,
        request_key: Optional[str] = None,
        broadcast_sink: Optional[List[Any]] = None,
        now: datetime | str | None = None,
    ) -> Dict[str, Any]:
        self.ensure_schema()
        seller = norm_actor(actor)
        buyer = norm_actor(to_user_id)
        if not buyer:
            raise MarketError("INVALID_TRANSFER", "to_user_id is required", status_code=400)
        if buyer == seller:
            raise MarketError("INVALID_TRANSFER", "cannot transfer to the current owner", status_code=400)
        price = float(price_cash or 0.0)
        if price < 0:
            raise MarketError("INVALID_PRICE", "resale price must not be negative", status_code=400)
        now_value = now_dt(now)
        now_iso = iso_utc(now_value)
        events: List[Any] = []
        with atomic_market_write():
            row = self._require_owned(seller, str(instance_id))
            status = str(row.get("status") or "")
            if status in {"CONSUMED", "DESTROYED"}:
                raise MarketError(
                    "RESALE_NOT_ALLOWED",
                    f"holding is {status}; it can no longer be resold",
                    status_code=409,
                )
            if status not in {"HELD", "ACTIVE"}:
                raise MarketError("RESALE_NOT_ALLOWED", f"holding is {status}", status_code=409)
            base = json_load(row.get("rights_json"), {})
            if not bool(base.get("resale")):
                raise MarketError("RESALE_NOT_ALLOWED", "holding carries no resale right", status_code=409)

            card_id = str(row.get("card_id"))
            conn = get_connection()
            ownership_rows = conn.execute(
                "SELECT user_id FROM news_ownership WHERE card_id = ?", (card_id,)
            ).fetchall()
            owners = {norm_actor(r["user_id"]) for r in ownership_rows}
            if any(owner != seller for owner in owners):
                raise MarketError("CARD_COOWNED", "card has multiple owners and cannot be resold exclusively", status_code=409)
            if seller not in owners:
                raise MarketError("OWNERSHIP_MISSING", "seller does not hold the card ownership", status_code=409)

            transfer_event_id = f"transfer:{row['instance_id']}:{uuid4()}"
            if price > 0:
                ensure_actor_can_act(buyer)
                spend_cash(account_id=buyer, amount=price, event_id=transfer_event_id)
                market_db.credit_cash_account(
                    account_id=seller,
                    amount=price,
                    event_id=transfer_event_id,
                    created_at=now_iso,
                )

            ownership_event = self._news.transfer_ownership(
                card_id=card_id,
                from_user_id=seller,
                to_user_id=buyer,
                transferred_by=seller,
                correlation_id=uuid4(),
                now=now_value,
            )
            events.append(ownership_event)

            credential_id = row.get("credential_id")
            credential_event = None
            if credential_id:
                try:
                    credential = rights_service.get_credential(str(credential_id), viewer_id=seller, at=now_value)
                    if credential is None or credential.get("holder_visible") is False:
                        raise MarketError("CREDENTIAL_NOT_FOUND", "intervention credential is unavailable", status_code=409)
                    if norm_actor(credential.get("holder_id")) != seller:
                        raise MarketError("HOLDER_MISMATCH", "intervention credential holder mismatch", status_code=409)
                    if not credential.get("valid") and str(credential.get("status")) != "ACTIVE":
                        raise MarketError(
                            "CREDENTIAL_UNAVAILABLE",
                            f"intervention credential is {credential.get('status')}",
                            status_code=409,
                        )
                    receipt_id_placeholder = f"rcpt:{uuid4()}"
                    credential_event = rights_service.transfer_credential(
                        credential_id=str(credential_id),
                        from_holder=seller,
                        to_holder=buyer,
                        expected_version=int(credential["version"]),
                        event_id=f"market:transfer:{row['instance_id']}:{receipt_id_placeholder}",
                        actor_id=seller,
                        now=now_value,
                    )
                except MarketError:
                    raise
                except (RightError, RightConflictError, RightUnavailableError, RightVersionError) as exc:
                    raise _map_right_error(exc) from exc

            receipt_id = f"rcpt:{uuid4()}"
            updated = market_db.update_instance(
                str(row["instance_id"]),
                owner_id=buyer,
                transferred_at=now_iso,
                updated_at=now_iso,
                last_receipt_id=receipt_id,
            )
            receipt_payload = {
                "receipt_id": receipt_id,
                "instance_id": str(row["instance_id"]),
                "card_id": card_id,
                "variant_id": row.get("variant_id"),
                "offer_id": row.get("offer_id"),
                "from_user_id": seller,
                "to_user_id": buyer,
                "seller_user_id": seller,
                "buyer_user_id": buyer,
                "price_cash": price,
                "card_ownership": {"card_id": card_id, "from_user_id": seller, "to_user_id": buyer},
                "credential_id": credential_id,
                "credential_event": (credential_event or {}).get("event_id"),
                "status": row.get("status"),
                "delivery_mode": row.get("delivery_mode"),
                "rights": effective_rights(market_db.get_instance(str(row["instance_id"])) or updated or row),
                "ledger_event_id": transfer_event_id if price > 0 else None,
                "transferred_at": now_iso,
            }
            market_db.insert_receipt(
                receipt_type="TRANSFER",
                actor_id=seller,
                subject_id=str(row["instance_id"]),
                offer_id=str(row.get("offer_id") or ""),
                instance_id=str(row["instance_id"]),
                card_id=card_id,
                correlation_id=None,
                payload=receipt_payload,
                created_at=now_iso,
                receipt_id=receipt_id,
            )
            market_db.insert_inventory_event(
                instance_id=str(row["instance_id"]),
                event_type="TRANSFERRED",
                actor_id=seller,
                from_owner_id=seller,
                to_owner_id=buyer,
                occurred_at=now_iso,
                receipt_id=receipt_id,
                payload={
                    "from_user_id": seller,
                    "to_user_id": buyer,
                    "price_cash": price,
                    "card_id": card_id,
                    "variant_id": row.get("variant_id"),
                    "credential_id": credential_id,
                    "credential_event": (credential_event or {}).get("event_id"),
                    "ledger_event_id": transfer_event_id if price > 0 else None,
                },
            )
            if broadcast_sink is not None:
                broadcast_sink.extend(events)
            return {
                "instance_id": str(row["instance_id"]),
                "card_id": card_id,
                "variant_id": row.get("variant_id"),
                "offer_id": row.get("offer_id"),
                "from_user_id": seller,
                "to_user_id": buyer,
                "price_cash": price,
                "ledger_event_id": transfer_event_id if price > 0 else None,
                "credential_id": credential_id,
                "credential_event": credential_event,
                "ownership": {"card_id": card_id, "owner_id": buyer},
                "status": row.get("status"),
                "delivery_mode": row.get("delivery_mode"),
                "receipt_id": receipt_id,
                "receipt": receipt_payload,
                "event_id": ownership_event.event_id,
                "correlation_id": ownership_event.correlation_id,
            }

    # -- destroy / consume ------------------------------------------------
    def destroy(
        self,
        actor: str,
        instance_id: str,
        *,
        reason: Optional[str] = None,
        request_key: Optional[str] = None,
        now: datetime | str | None = None,
    ) -> Dict[str, Any]:
        self.ensure_schema()
        player = norm_actor(actor)
        now_value = now_dt(now)
        now_iso = iso_utc(now_value)
        with atomic_market_write():
            row = self._require_owned(player, str(instance_id))
            status = str(row.get("status") or "")
            if status == "DESTROYED":
                raise MarketError("ALREADY_DESTROYED", "holding was already destroyed", status_code=409)
            if status == "CONSUMED":
                raise MarketError("INSTANCE_ALREADY_CONSUMED", "holding was already consumed", status_code=409)
            if status not in {"HELD", "ACTIVE"}:
                raise MarketError("INSTANCE_NOT_ACTIVE", f"holding is {status}", status_code=409)
            credential_id = row.get("credential_id")
            outstanding_credential = bool(credential_id)
            if credential_id:
                try:
                    credential = rights_service.get_credential(str(credential_id), viewer_id=player, at=now_value)
                    if credential is not None and credential.get("holder_visible") is not False:
                        cred_status = str(credential.get("status") or "").upper()
                        if cred_status == "USED":
                            raise MarketError("INSTANCE_ALREADY_CONSUMED", "intervention right was already consumed", status_code=409)
                        if cred_status in {"ACTIVE", "LOCKED"}:
                            rights_service.cancel_credential(
                                credential_id=str(credential_id),
                                actor_id=player,
                                expected_version=int(credential["version"]),
                                event_id=f"market:destroy:{row['instance_id']}",
                                now=now_value,
                            )
                        elif cred_status == "CANCELLED":
                            outstanding_credential = False
                        else:
                            outstanding_credential = False
                except MarketError:
                    raise
                except (RightError, RightConflictError, RightUnavailableError, RightVersionError) as exc:
                    raise _map_right_error(exc) from exc

            receipt_id = f"rcpt:{uuid4()}"
            updated = market_db.update_instance(
                str(row["instance_id"]),
                status="DESTROYED",
                destroyed_at=now_iso,
                updated_at=now_iso,
                last_receipt_id=receipt_id,
            )
            effective = effective_rights(updated or row)
            receipt_payload = {
                "receipt_id": receipt_id,
                "instance_id": str(row["instance_id"]),
                "card_id": row.get("card_id"),
                "variant_id": row.get("variant_id"),
                "offer_id": row.get("offer_id"),
                "status": "DESTROYED",
                "reason": reason,
                "destroyed_at": now_iso,
                "credential_id": credential_id,
                "intervention_voided": outstanding_credential,
                "resale_allowed": False,
                "rights": effective,
            }
            market_db.insert_receipt(
                receipt_type="DESTROY",
                actor_id=player,
                subject_id=str(row["instance_id"]),
                offer_id=str(row.get("offer_id") or ""),
                instance_id=str(row["instance_id"]),
                card_id=str(row.get("card_id") or ""),
                correlation_id=None,
                payload=receipt_payload,
                created_at=now_iso,
                receipt_id=receipt_id,
            )
            market_db.insert_inventory_event(
                instance_id=str(row["instance_id"]),
                event_type="DESTROYED",
                actor_id=player,
                from_owner_id=player,
                to_owner_id=player,
                occurred_at=now_iso,
                receipt_id=receipt_id,
                payload={
                    "reason": reason,
                    "credential_id": credential_id,
                    "intervention_voided": outstanding_credential,
                    "resale_allowed": False,
                },
            )
            return {
                "instance": self._instance_view(updated or row, viewer=player),
                "instance_id": str(row["instance_id"]),
                "status": "DESTROYED",
                "reason": reason,
                "resale_allowed": False,
                "credential_id": credential_id,
                "intervention_voided": outstanding_credential,
                "receipt_id": receipt_id,
                "receipt": receipt_payload,
            }

    def consume_intervention(
        self,
        actor: str,
        instance_id: str,
        *,
        action: Optional[str] = None,
        request_key: Optional[str] = None,
        world_hook: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
        allow_simulated: bool = False,
        now: datetime | str | None = None,
    ) -> Dict[str, Any]:
        """Consume one single-use world-intervention credential.

        The formal path (the default) executes the server-authored
        ``world_action`` configured on the holding's offer inside the same
        transaction as the credential consumption.  An unconfigured/unknown
        action fails explicitly with ``WORLD_ACTION_*``; it never falls back to
        a fake ``EXECUTED`` / ``simulated`` receipt.  ``allow_simulated=True``
        is an explicit non-formal escape hatch for offline callers only (the
        HTTP route never sets it).
        """
        self.ensure_schema()
        # Additive world tables are only created outside a caller transaction;
        # inside one, a missing table surfaces as an explicit 503 + rollback.
        world_intervention.prepare_schema()
        player = norm_actor(actor)
        now_value = now_dt(now)
        now_iso = iso_utc(now_value)
        with atomic_market_write():
            row = self._require_owned(player, str(instance_id))
            status = str(row.get("status") or "")
            if status == "CONSUMED":
                raise MarketError("INTERVENTION_ALREADY_CONSUMED", "intervention right was already consumed", status_code=409)
            if status == "DESTROYED":
                raise MarketError("INSTANCE_DESTROYED", "holding was destroyed", status_code=409)
            if status == "HELD":
                raise MarketError("INSTANCE_NOT_ACTIVE", "activate the MANUAL holding first", status_code=409)
            if status != "ACTIVE":
                raise MarketError("INSTANCE_NOT_ACTIVE", f"holding is {status}", status_code=409)
            rights = effective_rights(row)
            base = json_load(row.get("rights_json"), {})
            declared_kind = str(base.get("intervention_kind") or row.get("intervention_kind") or "").strip().upper()
            if not bool(base.get("intervene")) or not declared_kind:
                raise MarketError("INTERVENTION_NOT_AVAILABLE", "holding carries no world-intervention right", status_code=409)
            credential_id = row.get("credential_id")
            if not credential_id:
                raise MarketError("INTERVENTION_NOT_AVAILABLE", "no intervention credential has been issued", status_code=409)
            requested_action = str(action).strip().upper() if action is not None else None
            if requested_action and requested_action != declared_kind:
                raise MarketError(
                    "ACTION_NOT_DECLARED",
                    f"this holding can only perform {declared_kind}",
                    status_code=400,
                )

            # Trusted configuration always comes from the persisted offer
            # content authored in the room scenario/template/offer.  It is
            # resolved before the credential is consumed so an unconfigured or
            # invalid action can never spend the right.
            offer = market_db.get_offer(str(row.get("offer_id") or ""))
            config_error: Optional[world_intervention.WorldActionError] = None
            world_action: Optional[Dict[str, Any]] = None
            if offer is None:
                config_error = world_intervention.WorldActionError(
                    "WORLD_ACTION_OFFER_NOT_FOUND",
                    "the authoring offer is no longer available",
                    status_code=409,
                )
            else:
                try:
                    world_action = world_intervention.resolve_world_action(
                        offer, declared_kind=declared_kind
                    )
                except world_intervention.WorldActionError as exc:
                    config_error = exc
            if config_error is not None and not allow_simulated:
                raise config_error

            try:
                credential = rights_service.get_credential(str(credential_id), viewer_id=player, at=now_value)
                if credential is None or credential.get("holder_visible") is False:
                    raise MarketError("CREDENTIAL_NOT_FOUND", "intervention credential is unavailable", status_code=409)
                if norm_actor(credential.get("holder_id")) != player:
                    raise MarketError("HOLDER_MISMATCH", "intervention credential holder mismatch", status_code=409)
                if str(credential.get("status")) == "USED" or not credential.get("valid"):
                    raise MarketError("INTERVENTION_ALREADY_CONSUMED", "intervention credential is no longer active", status_code=409)
                consumed = rights_service.consume_credential(
                    credential_id=str(credential_id),
                    holder_id=player,
                    expected_version=int(credential["version"]),
                    event_id=f"market:consume:{row['instance_id']}",
                    actor_id=player,
                    now=now_value,
                )
            except MarketError:
                raise
            except (RightError, RightConflictError, RightUnavailableError, RightVersionError) as exc:
                raise _map_right_error(exc) from exc

            hook = world_hook or self._world_hook
            effect_input = {
                "instance_id": str(row["instance_id"]),
                "card_id": str(row.get("card_id") or ""),
                "variant_id": row.get("variant_id"),
                "offer_id": row.get("offer_id"),
                "intervention_kind": declared_kind,
                "action": declared_kind,
                "actor_id": player,
                "credential_id": credential_id,
                "occurred_at": now_iso,
            }
            if world_action is None:
                # Only reachable when allow_simulated=True was explicitly set
                # by a non-formal caller; clearly labelled, writes no world
                # state and is never reached through the HTTP route.
                world_effect = world_intervention.simulated_effect(
                    action_kind=declared_kind,
                    market_instance_id=str(row["instance_id"]),
                    offer_id=row.get("offer_id"),
                    recorded_at=now_iso,
                )
            elif hook is not None:
                world_effect = hook(dict(effect_input))
                if not isinstance(world_effect, Mapping):
                    raise MarketError("WORLD_HOOK_INVALID", "world hook must return a mapping", status_code=500)
                world_effect = dict(world_effect)
                if not allow_simulated and world_intervention.effect_is_simulated(world_effect):
                    raise MarketError(
                        "WORLD_ACTION_NOT_EXECUTED",
                        "world hook returned a simulated or failed effect on the formal path",
                        status_code=409,
                    )
            else:
                world_effect = world_intervention.execute_world_action(
                    effect_input,
                    news_service=self._news,
                    event_store=self._event_store,
                    now=now_value,
                )
                if not isinstance(world_effect, Mapping):
                    raise MarketError(
                        "WORLD_HOOK_INVALID",
                        "world action executor must return a mapping",
                        status_code=500,
                    )
                world_effect = dict(world_effect)
                if not allow_simulated and world_intervention.effect_is_simulated(world_effect):
                    raise MarketError(
                        "WORLD_ACTION_NOT_EXECUTED",
                        "world action executor returned a simulated or failed effect on the formal path",
                        status_code=409,
                    )

            receipt_id = f"rcpt:{uuid4()}"
            updated = market_db.update_instance(
                str(row["instance_id"]),
                status="CONSUMED",
                consumed_at=now_iso,
                updated_at=now_iso,
                last_receipt_id=receipt_id,
            )
            effective = effective_rights(updated or row)
            receipt_payload = {
                "receipt_id": receipt_id,
                "instance_id": str(row["instance_id"]),
                "card_id": row.get("card_id"),
                "variant_id": row.get("variant_id"),
                "offer_id": row.get("offer_id"),
                "action": declared_kind,
                "intervention_kind": declared_kind,
                "credential_id": credential_id,
                "credential_event": consumed,
                "world_effect": world_effect,
                "status": "CONSUMED",
                "consumed_at": now_iso,
                "resale_allowed": False,
                "rights": effective,
            }
            market_db.insert_receipt(
                receipt_type="CONSUME",
                actor_id=player,
                subject_id=str(row["instance_id"]),
                offer_id=str(row.get("offer_id") or ""),
                instance_id=str(row["instance_id"]),
                card_id=str(row.get("card_id") or ""),
                correlation_id=None,
                payload=receipt_payload,
                created_at=now_iso,
                receipt_id=receipt_id,
            )
            market_db.insert_inventory_event(
                instance_id=str(row["instance_id"]),
                event_type="CONSUMED",
                actor_id=player,
                from_owner_id=player,
                to_owner_id=player,
                occurred_at=now_iso,
                receipt_id=receipt_id,
                payload={
                    "action": declared_kind,
                    "intervention_kind": declared_kind,
                    "credential_id": credential_id,
                    "credential_event": consumed,
                    "world_effect": world_effect,
                    "resale_allowed": False,
                },
            )
            return {
                "instance": self._instance_view(updated or row, viewer=player),
                "instance_id": str(row["instance_id"]),
                "card_id": row.get("card_id"),
                "variant_id": row.get("variant_id"),
                "action": declared_kind,
                "intervention_kind": declared_kind,
                "credential_id": credential_id,
                "credential_event": consumed,
                "world_effect": world_effect,
                "resale_allowed": False,
                "status": "CONSUMED",
                "rights": effective,
                "permissions": effective,
                "receipt_id": receipt_id,
                "receipt": receipt_payload,
            }

    # -- disclosure -------------------------------------------------------
    def disclose(
        self,
        actor: str,
        instance_id: str,
        *,
        scope: str = "PUBLIC",
        reader_ids: Optional[Sequence[str]] = None,
        request_key: Optional[str] = None,
        now: datetime | str | None = None,
    ) -> Dict[str, Any]:
        self.ensure_schema()
        player = norm_actor(actor)
        now_value = now_dt(now)
        now_iso = iso_utc(now_value)
        scope_key = str(scope or "PUBLIC").strip().upper()
        if scope_key not in {"PUBLIC", "READERS", "OWNER"}:
            raise MarketError("INVALID_DISCLOSURE_SCOPE", scope_key, status_code=400)
        readers = [norm_actor(r) for r in (reader_ids or []) if str(r or "").strip()]
        if scope_key == "READERS" and not readers:
            raise MarketError("INVALID_DISCLOSURE_SCOPE", "READERS scope requires reader_ids", status_code=400)
        with atomic_market_write():
            row = self._require_owned(player, str(instance_id))
            base = json_load(row.get("rights_json"), {})
            variant_id = row.get("variant_id")
            if not bool(base.get("disclose")):
                raise MarketError("DISCLOSE_NOT_ALLOWED", "holding carries no disclosure right", status_code=403)
            if not variant_id:
                raise MarketError("NOTHING_TO_DISCLOSE", "holding has no delivered text yet", status_code=409)
            variant = news_db.get_variant(str(variant_id))
            if variant is None:
                raise MarketError("NOTHING_TO_DISCLOSE", "delivered variant is unavailable", status_code=409)
            text = str(variant.get("text") or "")
            text_hash = sha256_text(text)
            receipt_id = f"rcpt:{uuid4()}"
            receipt_payload = {
                "receipt_id": receipt_id,
                "disclosure_id": receipt_id,
                "instance_id": str(row["instance_id"]),
                "card_id": str(row.get("card_id") or ""),
                "variant_id": str(variant_id),
                "offer_id": row.get("offer_id"),
                "scope": scope_key,
                "reader_ids": readers if scope_key == "READERS" else [],
                "content_hash": row.get("content_hash"),
                "delivered_text_hash": text_hash,
                "disclosed_at": now_iso,
                "notice": "Disclosure records the disclosed version; it does not copy resale or intervention rights.",
            }
            market_db.insert_receipt(
                receipt_type="DISCLOSE",
                actor_id=player,
                subject_id=str(row["instance_id"]),
                offer_id=str(row.get("offer_id") or ""),
                instance_id=str(row["instance_id"]),
                card_id=str(row.get("card_id") or ""),
                correlation_id=None,
                payload=receipt_payload,
                created_at=now_iso,
                receipt_id=receipt_id,
            )
            market_db.insert_inventory_event(
                instance_id=str(row["instance_id"]),
                event_type="DISCLOSED",
                actor_id=player,
                from_owner_id=player,
                to_owner_id=player,
                occurred_at=now_iso,
                receipt_id=receipt_id,
                payload={
                    "scope": scope_key,
                    "reader_ids": receipt_payload["reader_ids"],
                    "variant_id": str(variant_id),
                    "delivered_text_hash": text_hash,
                },
            )
            return {
                "disclosure_id": receipt_id,
                "instance_id": str(row["instance_id"]),
                "card_id": str(row.get("card_id") or ""),
                "variant_id": str(variant_id),
                "scope": scope_key,
                "reader_ids": receipt_payload["reader_ids"],
                "text": text,
                "delivered_text_hash": text_hash,
                "content_hash": row.get("content_hash"),
                "disclosed_at": now_iso,
                "receipt_id": receipt_id,
                "receipt": receipt_payload,
                "notice": receipt_payload["notice"],
            }


__all__ = ["NewsInventoryService", "_map_right_error"]
