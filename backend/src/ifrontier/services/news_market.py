"""P1.4 black-market quotes, server-side pricing and delivery semantics.

The service owns the market side of the news store:

* **Quotes** (:mod:`news_market_offers`) are server-authored and immutable for
  their window: concrete ``shelf_item_id``, offer id, blueprint/content
  snapshot, server price, price version, validity, stock and buyer scope.
  Repricing or expiry supersedes a quote; an old quote can never transact at
  its old price.
* **Purchase** validates the quote, claims stock, charges the server price,
  creates the news card/variant, grants ownership and delivery and records the
  inventory instance/receipt - all in one caller transaction so a failure
  rolls everything back.
* **Delivery modes**: ``IMMEDIATE`` creates and delivers the variant;
  ``MANUAL`` holds the card/instance and only delivers text (and any deferred
  intervention right) on explicit activation; ``AUTO_CHAIN`` requires an
  explicit acknowledgement and either expands the declared ``chain_tree`` or
  starts a system chain.  Copying news text never creates an instance, right
  or credential.
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence
from uuid import UUID, uuid4

from ifrontier.domain.news.prototypes import (
    NewsPrototype,
    StoreTriggerMode,
    prototype_registry,
)
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import news_market as market_db
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import get_snapshot, spend_cash
from ifrontier.services.auth import same_actor
from ifrontier.services.game_time import parse_time_utc
from ifrontier.services.news import NewsService
from ifrontier.services.news_market_blueprint import (
    ensure_blueprint_offer as _ensure_blueprint_offer,
    make_blueprint_offer,
)
from ifrontier.services.news_market_chain import (
    expand_declared_chain_tree,
    start_system_chain,
)
from ifrontier.services.rights import issue_credential

from ifrontier.services.news_market_common import (
    DELIVERY_MODES,
    INTERVENTION_CREDENTIAL_KIND,
    SYSTEM_CHAIN_BROADCAST_KINDS,
    MarketError,
    _default_symbols,
    _get,
    _node_dict,
    atomic_market_write,
    effective_rights,
    ensure_actor_can_act,
    format_text,
    iso_utc,
    json_load,
    norm_actor,
    normalize_rights,
    normalize_symbols,
    now_dt,
    sha256_payload,
    sha256_text,
)


class NewsMarketService:
    """Server-authoritative quote, purchase and AUTO_CHAIN delivery service."""

    def __init__(
        self,
        news_service: NewsService,
        *,
        event_store: Optional[SqliteEventStore] = None,
        chain_starter: Optional[Callable[..., Dict[str, Any]]] = None,
    ) -> None:
        self._news = news_service
        self._event_store = event_store or SqliteEventStore()
        self._chain_starter = chain_starter

    # -- schema / clock ---------------------------------------------------
    def ensure_schema(self) -> None:
        market_db.ensure_news_market_schema()

    def _chain_start(self, **kwargs: Any) -> Dict[str, Any]:
        if self._chain_starter is not None:
            return self._chain_starter(**kwargs)
        from ifrontier.services.news_tick import NewsTickEngine

        engine = NewsTickEngine(self._event_store, self._news)
        return engine.start_chain(**kwargs)

    # -- offer construction ----------------------------------------------
    def create_offer(
        self,
        *,
        buyer_user_id: Optional[str] = None,
        audience: str = "USER",
        kind: str = "RUMOR",
        blueprint_id: Optional[str] = None,
        source: str = "test",
        scenario_id: Optional[str] = None,
        delivery_mode: str = "IMMEDIATE",
        price_cash: float = 0.0,
        text_template: Optional[str] = None,
        description: str = "",
        truth_payload: Optional[Dict[str, Any]] = None,
        symbols: Optional[Sequence[str]] = None,
        tags: Optional[Sequence[str]] = None,
        rarity: str = "COMMON",
        faction: Optional[str] = None,
        image_uri: Optional[str] = None,
        image_anchor_id: Optional[str] = None,
        chain_kind: Optional[str] = None,
        chain_defaults: Optional[Dict[str, Any]] = None,
        chain_tree: Optional[Sequence[Any]] = None,
        rights: Optional[Dict[str, Any]] = None,
        intervention_kind: Optional[str] = None,
        stock_total: int = 1,
        valid_seconds: int = 3600,
        valid_until: Optional[str] = None,
        requires_symbols: bool = False,
        assigned_symbol: Optional[str] = None,
        config_index: Optional[int] = None,
        config_hash: Optional[str] = None,
        now: datetime | str | None = None,
        **extra_content: Any,
    ) -> Dict[str, Any]:
        """Persist one explicit server quote (used by catalogs, adapters, tests)."""
        self.ensure_schema()
        now_value = now_dt(now)
        now_iso = iso_utc(now_value)
        mode = str(delivery_mode or "IMMEDIATE").strip().upper()
        if mode not in DELIVERY_MODES:
            raise MarketError("INVALID_DELIVERY_MODE", mode, status_code=400)
        kind_key = str(kind or "RUMOR").strip().upper()
        price = float(price_cash or 0.0)
        if price < 0:
            raise MarketError("INVALID_PRICE", "price must not be negative", status_code=400)
        audience_key = str(audience or "USER").strip().upper()
        if audience_key not in {"USER", "PUBLIC"}:
            raise MarketError("INVALID_AUDIENCE", audience_key, status_code=400)
        buyer = norm_actor(buyer_user_id) if audience_key == "USER" else None
        if audience_key == "USER" and not buyer:
            raise MarketError("INVALID_AUDIENCE", "USER audience requires a buyer", status_code=400)

        nodes = [_node_dict(n) for n in (chain_tree or [])]
        template = str(text_template if text_template is not None else (description or ""))
        content: Dict[str, Any] = {
            "text_template": template,
            "description": str(description or template),
            "truth_payload": dict(truth_payload or {}),
            "tags": [str(t) for t in (tags or [])],
            "rarity": str(rarity or "COMMON").upper(),
            "faction": faction,
            "image_uri": image_uri,
            "image_anchor_id": image_anchor_id,
            "blueprint_id": blueprint_id,
            "chain_kind": str(chain_kind or kind_key).upper() if mode == "AUTO_CHAIN" else None,
            "chain_defaults": dict(chain_defaults or {}),
            "chain_tree": nodes,
            "preview_text": format_text(template, [assigned_symbol] if assigned_symbol else []),
            "default_ttl_hours": 6,
        }
        if extra_content:
            content.update({k: v for k, v in extra_content.items() if v is not None})
        rights_input: Dict[str, Any] = dict(rights) if isinstance(rights, Mapping) else {}
        if intervention_kind:
            rights_input.setdefault("intervention_kind", intervention_kind)
            rights_input.setdefault("intervene", True)
        normalized_rights = normalize_rights(rights_input, delivery_mode=mode)
        content_hash = sha256_payload(content)
        scope = {
            "requires_symbols": bool(requires_symbols),
            "assigned_symbol": str(assigned_symbol).strip().upper() if assigned_symbol else None,
            "allowed_symbols": [],
        }
        meta = {
            "content_hash": content_hash,
            "buyer_scope": {"mode": audience_key, **({"user_id": buyer} if buyer else {})},
            "config_index": config_index,
            "config_hash": config_hash,
            "source": source,
            "scenario_id": scenario_id,
        }
        valid = iso_utc(now_value + timedelta(seconds=int(valid_seconds or 3600)))
        if valid_until:
            parsed = parse_time_utc(valid_until, name="valid_until")
            valid = iso_utc(parsed)
        row = market_db.insert_offer(
            {
                "offer_id": f"offer:{uuid4()}",
                "shelf_item_id": f"shelf:{uuid4()}",
                "buyer_user_id": buyer,
                "audience": audience_key,
                "kind": kind_key,
                "blueprint_id": blueprint_id,
                "source": str(source or "test"),
                "scenario_id": scenario_id,
                "delivery_mode": mode,
                "price_cash": price,
                "price_version": 1,
                "stock_total": max(1, int(stock_total or 1)),
                "stock_remaining": max(1, int(stock_total or 1)),
                "unique_instance": True,
                "valid_until": valid,
                "status": "OFFERED",
                "content_json": content,
                "rights_json": normalized_rights,
                "scope_json": scope,
                "meta_json": meta,
                "created_at": now_iso,
                "updated_at": now_iso,
            }
        )
        return self._offer_view(row)

    def _offer_view(self, row: Mapping[str, Any]) -> Dict[str, Any]:
        content = json_load(row.get("content_json"), {})
        rights = json_load(row.get("rights_json"), {})
        scope = json_load(row.get("scope_json"), {})
        meta = json_load(row.get("meta_json"), {})
        mode = str(row.get("delivery_mode") or "IMMEDIATE").upper()
        kind = str(row.get("kind") or "")
        nodes = content.get("chain_tree") or []
        chain_kind = content.get("chain_kind") if mode == "AUTO_CHAIN" else None
        delivery = {
            "IMMEDIATE": "VARIANT_ON_PURCHASE",
            "MANUAL": "VARIANT_ON_ACTIVATION",
            "AUTO_CHAIN": "CHAIN_TREE" if nodes else "SYSTEM_CHAIN",
        }.get(mode, "VARIANT_ON_PURCHASE")
        intervention = None
        if rights.get("intervene"):
            intervention = {
                "kind": rights.get("intervention_kind"),
                "single_use": True,
                "credential_kind": INTERVENTION_CREDENTIAL_KIND,
                "delivery": "ON_ACTIVATION" if mode == "MANUAL" else "ON_PURCHASE",
            }
        effects: Dict[str, Any] = {
            "delivery": delivery,
            "delivery_mode": mode,
            "delivered_to_buyer_on_purchase": mode == "IMMEDIATE" or (mode == "AUTO_CHAIN" and bool(nodes)),
            "requires_ack": mode == "AUTO_CHAIN",
            "declared": True,
            "chain_preview": [
                {
                    "node_id": n.get("node_id"),
                    "kind": n.get("kind"),
                    "text": n.get("text"),
                    "scheduled_delay_seconds": n.get("scheduled_delay_seconds"),
                    "activation_prob": n.get("activation_prob"),
                    "parent_node_id": n.get("parent_node_id"),
                    "symbols": n.get("symbols") or [],
                    "tags": n.get("tags") or [],
                }
                for n in nodes
            ],
            "chain_kind": chain_kind,
            "chain_defaults": dict(content.get("chain_defaults") or {}) if (mode == "AUTO_CHAIN" and not nodes) else {},
            "node_count": len(nodes),
            "intervention": intervention,
        }
        audience = str(row.get("audience") or "USER").upper()
        buyer_scope = {"mode": audience}
        if audience == "USER":
            buyer_scope["user_id"] = row.get("buyer_user_id")
        return {
            "offer_id": str(row.get("offer_id")),
            "shelf_item_id": str(row.get("shelf_item_id")),
            "kind": kind,
            "blueprint_id": row.get("blueprint_id"),
            "content_hash": str(meta.get("content_hash") or sha256_payload(content)),
            "source": row.get("source"),
            "scenario_id": row.get("scenario_id"),
            "delivery_mode": mode,
            "trigger_mode": mode,
            "price_cash": float(row.get("price_cash") or 0.0),
            "price_version": int(row.get("price_version") or 1),
            "valid_until": row.get("valid_until"),
            "expires_at": row.get("valid_until"),
            "stock_total": int(row.get("stock_total") or 1),
            "stock_remaining": int(row.get("stock_remaining") or 0),
            "unique_instance": bool(row.get("unique_instance", 1)),
            "status": str(row.get("status") or "OFFERED"),
            "buyer_scope": buyer_scope,
            "requires_symbols": bool(scope.get("requires_symbols")),
            "assigned_symbol": scope.get("assigned_symbol"),
            "symbol": scope.get("assigned_symbol"),
            "rights": dict(rights),
            "permissions": dict(rights),
            "effects": effects,
            "preview_text": str(content.get("preview_text") or content.get("text_template") or ""),
            "description": str(content.get("description") or ""),
            "rarity": str(content.get("rarity") or "COMMON"),
            "faction": content.get("faction"),
            "tags": list(content.get("tags") or []),
            "default_ttl_hours": int(content.get("default_ttl_hours") or 6),
            "preview_image_uri": content.get("image_uri"),
            "chain_kind": chain_kind or str(kind),
            "chain_defaults": dict(content.get("chain_defaults") or {}) if mode == "AUTO_CHAIN" else {},
        }

    # -- catalog ----------------------------------------------------------
    def list_catalog(
        self,
        actor: str,
        *,
        source: str = "blueprint",
        config_items: Optional[Sequence[Any]] = None,
        scenario_id: Optional[str] = None,
        force_refresh: bool = False,
        now: datetime | str | None = None,
    ) -> Dict[str, Any]:
        self.ensure_schema()
        player = norm_actor(actor)
        now_value = now_dt(now)
        now_iso = iso_utc(now_value)
        source_key = str(source or "blueprint").lower()
        items: List[Dict[str, Any]] = []
        with atomic_market_write():
            market_db.expire_stale_offers(now_iso=now_iso, buyer_user_id=player)
            if source_key == "blueprint":
                items = self._catalog_blueprint(player, now_value=now_value, now_iso=now_iso, force_refresh=force_refresh)
            else:
                items = self._catalog_config(
                    player,
                    source=source_key,
                    config_items=list(config_items or []),
                    scenario_id=scenario_id,
                    now_value=now_value,
                    now_iso=now_iso,
                    force_refresh=force_refresh,
                )
            public_rows = [
                row
                for row in market_db.list_offers_for_buyer(player)
                if str(row.get("audience")) == "PUBLIC" and str(row.get("valid_until")) > now_iso
            ]
        seen: set[str] = set()
        views: List[Dict[str, Any]] = []
        for row in [*items, *public_rows]:
            offer_id = str(row.get("offer_id"))
            if offer_id in seen:
                continue
            seen.add(offer_id)
            views.append(self._offer_view(row))
        expires_at = now_iso
        for view in views:
            value = str(view.get("valid_until") or "")
            if value > expires_at:
                expires_at = value
        return {"items": views, "expires_at": expires_at, "source": source_key}

    def _catalog_blueprint(
        self,
        actor: str,
        *,
        now_value: datetime,
        now_iso: str,
        force_refresh: bool,
    ) -> List[Dict[str, Any]]:
        active = [
            row
            for row in market_db.list_offers_for_buyer(actor)
            if str(row.get("audience")) == "USER"
            and str(row.get("source")) == "blueprint"
            and str(row.get("valid_until")) > now_iso
        ]
        if force_refresh:
            market_db.supersede_active_offers(buyer_user_id=actor, now_iso=now_iso, audience="USER")
            active = []
        if active:
            return active

        try:
            net_worth = float(get_snapshot(actor).total_valuation)
        except Exception:
            net_worth = 0.0
        shelf = self._news.generate_market_shelf(
            player_id=actor,
            player_net_worth=net_worth,
            shelf_size=8,
            force_refresh=True,
            now=now_value,
        )
        expires_at = str(shelf.get("expires_at") or "")
        try:
            valid_dt = parse_time_utc(expires_at, name="expires_at") if expires_at else now_value + timedelta(hours=1)
        except ValueError:
            valid_dt = now_value + timedelta(hours=1)
        if valid_dt <= now_value:
            valid_dt = now_value + timedelta(hours=1)
        symbols_pool = _default_symbols()
        created: List[Dict[str, Any]] = []
        seen_kinds: set[str] = set()
        for bp, price in shelf.get("items") or []:
            if not isinstance(bp, NewsPrototype):
                continue
            # One active quote per blueprint kind on the default shelf keeps
            # legacy kind-only requests unambiguous.  Configured stores may
            # still expose several same-kind quotes with different price/content.
            kind_key = str(bp.kind).upper()
            if kind_key in seen_kinds:
                continue
            seen_kinds.add(kind_key)
            created.append(
                make_blueprint_offer(self, 
                    bp,
                    float(price),
                    actor=actor,
                    now_value=now_value,
                    valid_until=iso_utc(valid_dt),
                    symbols_pool=symbols_pool,
                )
            )
        return [row for row in created if row is not None]

    def ensure_blueprint_offer(
        self,
        actor: str,
        kind: str,
        *,
        now: datetime | str | None = None,
    ) -> Dict[str, Any]:
        """Legacy adapter helper: delegate to the blueprint quoting module."""
        return _ensure_blueprint_offer(self, actor, kind, now=now)

    def _catalog_config(
        self,
        actor: str,
        *,
        source: str,
        config_items: Sequence[Any],
        scenario_id: Optional[str],
        now_value: datetime,
        now_iso: str,
        force_refresh: bool,
    ) -> List[Dict[str, Any]]:
        symbols_pool = _default_symbols()
        active_rows = market_db.list_offers_for_buyer(actor)
        active_config = [
            row
            for row in active_rows
            if str(row.get("audience")) == "USER"
            and str(row.get("source")) == source
            and (row.get("scenario_id") or None) == (scenario_id or None)
            and str(row.get("valid_until")) > now_iso
        ]
        by_index: Dict[int, List[Dict[str, Any]]] = {}
        for row in active_config:
            meta = json_load(row.get("meta_json"), {})
            idx = meta.get("config_index")
            if idx is None:
                continue
            by_index.setdefault(int(idx), []).append(row)
        if force_refresh:
            for row in active_config:
                market_db.mark_offer_status(str(row["offer_id"]), "SUPERSEDED", updated_at=now_iso)
            by_index = {}

        created: List[Dict[str, Any]] = []
        for idx, item in enumerate(config_items):
            kind_key = str(_get(item, "kind", "RUMOR") or "RUMOR").strip().upper()
            mode = str(_get(item, "trigger_mode", "IMMEDIATE") or "IMMEDIATE").strip().upper()
            if mode not in DELIVERY_MODES:
                raise MarketError("INVALID_DELIVERY_MODE", f"{kind_key}: {mode}", status_code=400)
            description = str(_get(item, "description", "") or "")
            tags = [str(t) for t in (_get(item, "tags", []) or [])]
            rarity = str(_get(item, "rarity", "") or "").upper()
            requires = bool(_get(item, "requires_symbols", False))
            chain_kind = str(_get(item, "chain_kind", None) or kind_key).upper()
            chain_defaults = dict(_get(item, "chain_defaults", {}) or {})
            chain_tree_raw = list(_get(item, "chain_tree", []) or [])
            chain_tree = [_node_dict(node) for node in chain_tree_raw]
            bp_pool = prototype_registry.find_by_kind(kind_key)
            bp = bp_pool[0] if bp_pool else None
            if not rarity:
                rarity = str(getattr(bp.rarity, "value", bp.rarity)) if bp else "COMMON"
            if not description and bp is not None:
                templates = list(getattr(bp, "templates", []) or [])
                description = random.choice(templates) if templates else str(bp.description or "")
            if not description:
                description = str(_get(item, "kind", kind_key))
            truth_payload = dict(getattr(bp, "behavior_bindings", {}) or {}) if bp is not None else {}
            image_uri = (bp.image_pool[0] if bp is not None and bp.image_pool else None)
            assigned = symbols_pool[0] if requires and symbols_pool else None
            rights_override = _get(item, "rights", None)
            if not isinstance(rights_override, Mapping):
                rights_override = chain_defaults.get("rights") if isinstance(chain_defaults.get("rights"), Mapping) else {}
            intervention_kind = _get(item, "intervention_kind", None) or chain_defaults.get("intervention_kind")
            rights_input = dict(rights_override)
            if intervention_kind:
                rights_input["intervention_kind"] = intervention_kind
                rights_input.setdefault("intervene", True)
            config_fingerprint = sha256_payload(
                {
                    "kind": kind_key,
                    "mode": mode,
                    "description": description,
                    "tags": tags,
                    "rarity": rarity,
                    "requires_symbols": requires,
                    "chain_kind": chain_kind,
                    "chain_defaults": chain_defaults,
                    "chain_tree": chain_tree,
                    "rights": rights_input,
                    "intervention_kind": intervention_kind,
                }
            )
            existing = by_index.get(idx, [])
            matched = None
            for row in existing:
                meta = json_load(row.get("meta_json"), {})
                if str(meta.get("config_hash") or "") == config_fingerprint:
                    matched = row
                    break
            if matched is not None:
                created.append(matched)
                continue
            for row in existing:
                market_db.mark_offer_status(str(row["offer_id"]), "SUPERSEDED", updated_at=now_iso)
            offer = self.create_offer(
                buyer_user_id=actor,
                kind=kind_key,
                blueprint_id=(bp.full_id if bp is not None else None),
                source=source,
                scenario_id=scenario_id,
                delivery_mode=mode,
                price_cash=float(_get(item, "price_cash", 0.0) or 0.0),
                text_template=description,
                description=description,
                truth_payload=truth_payload,
                tags=tags,
                rarity=rarity,
                faction=(bp.faction if bp is not None else None),
                image_uri=image_uri,
                chain_kind=chain_kind,
                chain_defaults=chain_defaults,
                chain_tree=chain_tree,
                rights=rights_input,
                intervention_kind=intervention_kind,
                stock_total=1,
                requires_symbols=requires,
                assigned_symbol=assigned,
                config_index=idx,
                config_hash=config_fingerprint,
                now=now_value,
            )
            created.append(market_db.get_offer(offer["offer_id"]))
        return [row for row in created if row is not None]

    # -- repricing --------------------------------------------------------
    def reprice_offer(
        self,
        offer_id: str,
        new_price_cash: float,
        *,
        valid_seconds: int = 3600,
        now: datetime | str | None = None,
    ) -> Dict[str, Any]:
        self.ensure_schema()
        now_value = now_dt(now)
        now_iso = iso_utc(now_value)
        price = float(new_price_cash)
        if price <= 0:
            raise MarketError("INVALID_PRICE", "new price must be positive", status_code=400)
        with atomic_market_write():
            row = market_db.get_offer(str(offer_id))
            if row is None:
                raise MarketError("OFFER_NOT_FOUND", "offer not found or not accessible", status_code=404)
            status = str(row.get("status") or "")
            if status != "OFFERED":
                raise MarketError(
                    "OFFER_NOT_REPRICEABLE",
                    f"offer is {status}",
                    status_code=409,
                )
            market_db.mark_offer_status(str(row["offer_id"]), "SUPERSEDED", updated_at=now_iso)
            new_row = dict(row)
            for json_key in ("content_json", "rights_json", "scope_json", "meta_json"):
                new_row[json_key] = json_load(row.get(json_key), {})
            new_row.update(
                {
                    "offer_id": f"offer:{uuid4()}",
                    "price_cash": price,
                    "price_version": int(row.get("price_version") or 1) + 1,
                    "valid_until": iso_utc(now_value + timedelta(seconds=int(valid_seconds or 3600))),
                    "status": "OFFERED",
                    "created_at": now_iso,
                    "updated_at": now_iso,
                }
            )
            new_row.pop("stock_remaining", None)
            new_row["stock_remaining"] = int(row.get("stock_remaining") or 0)
            new_row.pop("stock_total", None)
            new_row["stock_total"] = int(row.get("stock_total") or 1)
            new_row.pop("unique_instance", None)
            new_row["unique_instance"] = bool(row.get("unique_instance", 1))
            meta = json_load(row.get("meta_json"), {})
            meta["content_hash"] = meta.get("content_hash") or sha256_payload(json_load(row.get("content_json"), {}))
            meta["repriced_from"] = str(row["offer_id"])
            new_row["meta_json"] = meta
            inserted = market_db.insert_offer(new_row)
            market_db.insert_receipt(
                receipt_type="REPRICE",
                actor_id="admin:market",
                subject_id=str(inserted["offer_id"]),
                offer_id=str(inserted["offer_id"]),
                card_id=None,
                correlation_id=None,
                payload={
                    "previous_offer_id": str(row["offer_id"]),
                    "offer_id": str(inserted["offer_id"]),
                    "shelf_item_id": str(inserted["shelf_item_id"]),
                    "old_price_cash": float(row.get("price_cash") or 0.0),
                    "new_price_cash": price,
                    "price_version": int(inserted.get("price_version") or 1),
                    "valid_until": inserted.get("valid_until"),
                },
                created_at=now_iso,
            )
            return self._offer_view(inserted)

    # -- purchase ---------------------------------------------------------
    def purchase(
        self,
        *,
        actor: str,
        offer_id: str,
        expected_price_cash: Optional[float] = None,
        expected_price_version: Optional[int] = None,
        max_price_cash: Optional[float] = None,
        price_cash: Optional[float] = None,
        symbols: Optional[Sequence[str]] = None,
        accept_auto_chain: bool = False,
        correlation_id: Optional[UUID] = None,
        request_key: Optional[str] = None,
        broadcast_sink: Optional[List[Any]] = None,
        chain_starter: Optional[Callable[..., Dict[str, Any]]] = None,
        now: datetime | str | None = None,
    ) -> Dict[str, Any]:
        self.ensure_schema()
        player = norm_actor(actor)
        now_value = now_dt(now)
        now_iso = iso_utc(now_value)
        requested_symbols = normalize_symbols(symbols)
        budget_values = [float(v) for v in (max_price_cash, price_cash) if v is not None]

        with atomic_market_write():
            offer = market_db.get_offer(str(offer_id))
            if offer is None:
                raise MarketError("OFFER_NOT_FOUND", "offer not found or not accessible", status_code=404)
            audience = str(offer.get("audience") or "USER").upper()
            if audience == "USER" and not same_actor(offer.get("buyer_user_id"), player):
                raise MarketError("OFFER_NOT_FOUND", "offer not found or not accessible", status_code=404)
            # The old route checked player eligibility before quote/business
            # checks; keep that precedence so a bankrupt/spectator player is
            # refused regardless of the request budget.
            ensure_actor_can_act(player)
            if str(offer.get("status") or "") != "OFFERED":
                status = str(offer.get("status"))
                if status == "SOLD_OUT":
                    raise MarketError("SOLD_OUT", "offer stock is exhausted", status_code=409)
                if status == "SUPERSEDED":
                    raise MarketError("OFFER_SUPERSEDED", "quote was superseded; refresh the catalog", status_code=409)
                if status == "EXPIRED":
                    raise MarketError("OFFER_EXPIRED", "quote has expired; refresh the catalog", status_code=409)
                raise MarketError("OFFER_NOT_AVAILABLE", f"offer is {status}", status_code=409)
            try:
                valid_until = parse_time_utc(offer.get("valid_until"), name="valid_until")
            except ValueError:
                valid_until = now_value - timedelta(seconds=1)
            if valid_until <= now_value:
                raise MarketError("OFFER_EXPIRED", "quote has expired; refresh the catalog", status_code=409)
            if int(offer.get("stock_remaining") or 0) <= 0:
                raise MarketError("SOLD_OUT", "offer stock is exhausted", status_code=409)

            # Request-shape problems (missing required symbols, undeclared
            # AUTO_CHAIN trigger) are refused before price/budget negotiation.
            scope = json_load(offer.get("scope_json"), {})
            requires_symbols = bool(scope.get("requires_symbols"))
            if requires_symbols and not requested_symbols:
                raise MarketError("SYMBOLS_REQUIRED", "symbols required for this offer", status_code=400)
            allowed_symbols = normalize_symbols(scope.get("allowed_symbols") or [])
            if allowed_symbols and requested_symbols:
                unavailable = [s for s in requested_symbols if s not in allowed_symbols]
                if unavailable:
                    raise MarketError("SYMBOLS_NOT_AVAILABLE", ", ".join(unavailable), status_code=400)
            resolved_symbols = list(requested_symbols)
            mode = str(offer.get("delivery_mode") or "IMMEDIATE").upper()
            if mode == "AUTO_CHAIN" and not accept_auto_chain:
                raise MarketError(
                    "AUTO_CHAIN_ACK_REQUIRED",
                    "accept_auto_chain=true is required; this purchase triggers declared story content",
                    status_code=409,
                )

            server_price = float(offer.get("price_cash") or 0.0)
            if server_price <= 0:
                raise MarketError("INVALID_PRICE", "offer has no valid server price", status_code=409)
            price_version = int(offer.get("price_version") or 1)
            if expected_price_version is not None and int(expected_price_version) != price_version:
                raise MarketError(
                    "PRICE_CHANGED",
                    "quote price version changed; refresh the catalog",
                    status_code=409,
                    extra={"current_price_version": price_version},
                )
            if expected_price_cash is not None and abs(float(expected_price_cash) - server_price) > 1e-6:
                raise MarketError(
                    "PRICE_CHANGED",
                    "quote price changed; refresh the catalog",
                    status_code=409,
                    extra={"current_price_cash": server_price},
                )
            for budget in budget_values:
                if budget + 1e-9 < server_price:
                    raise MarketError(
                        "PRICE_ABOVE_BUDGET",
                        "server price exceeds the buyer's maximum acceptable budget",
                        status_code=409,
                        extra={"current_price_cash": server_price},
                    )

            # Atomic stock claim inside the caller transaction.  If the last
            # unit raced away, re-read for the most precise refusal.
            if not market_db.claim_offer_stock(offer_id=str(offer["offer_id"]), now_iso=now_iso):
                fresh = market_db.get_offer(str(offer["offer_id"])) or {}
                fresh_status = str(fresh.get("status") or "")
                if fresh_status == "SOLD_OUT" or int(fresh.get("stock_remaining") or 0) <= 0:
                    raise MarketError("SOLD_OUT", "offer stock is exhausted", status_code=409)
                if fresh_status == "SUPERSEDED":
                    raise MarketError("OFFER_SUPERSEDED", "quote was superseded; refresh the catalog", status_code=409)
                raise MarketError("OFFER_EXPIRED", "quote has expired; refresh the catalog", status_code=409)

            purchase_id = f"pur:{uuid4()}"
            instance_id = f"inst:{uuid4()}"
            receipt_id = f"rcpt:{uuid4()}"
            corr = correlation_id if correlation_id is not None else uuid4()

            # Server price is the only transacted price; legacy price_cash was
            # already checked as a budget and is never used as the charge.
            spend_cash(account_id=player, amount=server_price, event_id=purchase_id)

            content = json_load(offer.get("content_json"), {})
            rights = normalize_rights(json_load(offer.get("rights_json"), {}), delivery_mode=mode)
            meta = json_load(offer.get("meta_json"), {})
            content_hash = str(meta.get("content_hash") or sha256_payload(content))
            kind_key = str(offer.get("kind") or "RUMOR")
            template = str(content.get("text_template") or content.get("description") or "")
            text = format_text(template, resolved_symbols)
            truth_payload = dict(content.get("truth_payload") or {})
            truth_payload.update(
                {
                    "market_purchase_id": purchase_id,
                    "offer_id": str(offer["offer_id"]),
                    "shelf_item_id": str(offer["shelf_item_id"]),
                    "market_content_hash": content_hash,
                }
            )
            tags = list(content.get("tags") or [])
            rarity = str(content.get("rarity") or "COMMON").upper()
            faction = content.get("faction")
            image_uri = content.get("image_uri")
            image_anchor_id = content.get("image_anchor_id")
            nodes = list(content.get("chain_tree") or [])
            chain_info: Optional[Dict[str, Any]] = None
            attack_kind = str(kind_key).upper()
            events: List[Any] = []

            def _remember(event: Any) -> Any:
                if event is not None:
                    events.append(event)
                return event

            deferred_credential = mode == "MANUAL" and bool(rights.get("intervene"))
            credential_id: Optional[str] = None
            delivered_text_hash: Optional[str] = None
            delivery_id: Optional[str] = None
            delivery_event: Any = None
            variant_event: Any = None
            ownership_event: Any = None
            variant_id: Optional[str] = None
            chain_id: Optional[str] = None
            card_id: str = ""

            if mode == "IMMEDIATE":
                card_id, card_event = self._news.create_card(
                    kind=kind_key,
                    image_anchor_id=image_anchor_id,
                    image_uri=image_uri,
                    truth_payload=truth_payload,
                    symbols=resolved_symbols,
                    tags=tags,
                    actor_id=player,
                    rarity=rarity,
                    correlation_id=corr,
                    now=now_value,
                )
                _remember(card_event)
                variant_id, variant_event = self._news.emit_variant(
                    card_id=card_id,
                    author_id=player,
                    text=text,
                    parent_variant_id=None,
                    influence_cost=0.0,
                    risk_roll=None,
                    correlation_id=corr,
                    now=now_value,
                )
                _remember(variant_event)
                ownership_event = self._news.grant_ownership(
                    card_id=card_id,
                    to_user_id=player,
                    granter_id="system",
                    correlation_id=corr,
                    now=now_value,
                )
                _remember(ownership_event)
                delivery_id, delivery_event = self._news.deliver_variant(
                    variant_id=variant_id,
                    to_player_id=player,
                    from_actor_id="system",
                    visibility_level="NORMAL",
                    delivery_reason="PURCHASED",
                    correlation_id=corr,
                    now=now_value,
                )
                _remember(delivery_event)
                delivered_text_hash = sha256_text(text)
                status = "ACTIVE"
                delivery_state = "DELIVERED"
                activated_at: Optional[str] = now_iso
            elif mode == "MANUAL":
                card_id, card_event = self._news.create_card(
                    kind=kind_key,
                    image_anchor_id=image_anchor_id,
                    image_uri=image_uri,
                    truth_payload=truth_payload,
                    symbols=resolved_symbols,
                    tags=tags,
                    actor_id=player,
                    rarity=rarity,
                    correlation_id=corr,
                    now=now_value,
                )
                _remember(card_event)
                ownership_event = self._news.grant_ownership(
                    card_id=card_id,
                    to_user_id=player,
                    granter_id="system",
                    correlation_id=corr,
                    now=now_value,
                )
                _remember(ownership_event)
                status = "HELD"
                delivery_state = "PENDING"
                activated_at = None
            else:  # AUTO_CHAIN
                if nodes:
                    root_tags = [*tags, "store_chain_root"]
                    card_id, card_event = self._news.create_card(
                        kind=kind_key,
                        image_anchor_id=image_anchor_id,
                        image_uri=image_uri,
                        truth_payload=truth_payload,
                        symbols=resolved_symbols,
                        tags=root_tags,
                        actor_id=player,
                        rarity=rarity,
                        correlation_id=corr,
                        now=now_value,
                    )
                    _remember(card_event)
                    variant_id, variant_event = self._news.emit_variant(
                        card_id=card_id,
                        author_id=player,
                        text=text,
                        parent_variant_id=None,
                        influence_cost=0.0,
                        risk_roll=None,
                        correlation_id=corr,
                        now=now_value,
                    )
                    _remember(variant_event)
                    ownership_event = self._news.grant_ownership(
                        card_id=card_id,
                        to_user_id=player,
                        granter_id="system",
                        correlation_id=corr,
                        now=now_value,
                    )
                    _remember(ownership_event)
                    delivery_id, delivery_event = self._news.deliver_variant(
                        variant_id=variant_id,
                        to_player_id=player,
                        from_actor_id="system",
                        visibility_level="NORMAL",
                        delivery_reason="PURCHASED",
                        correlation_id=corr,
                        now=now_value,
                    )
                    _remember(delivery_event)
                    delivered_text_hash = sha256_text(text)
                    if attack_kind in SYSTEM_CHAIN_BROADCAST_KINDS:
                        _count, broadcast_event = self._news.broadcast_variant(
                            variant_id=variant_id,
                            channel="GLOBAL_MANDATORY",
                            visibility_level="NORMAL",
                            actor_id=player,
                            limit_users=5000,
                            correlation_id=corr,
                            now=now_value,
                        )
                        _remember(broadcast_event)
                    _summaries, chain_info = expand_declared_chain_tree(
                        news_service=self._news,
                        chain_tree=nodes,
                        root_card_id=card_id,
                        actor=player,
                        purchase_id=purchase_id,
                        base_time=now_value,
                        symbols=resolved_symbols,
                        tags=tags,
                        correlation_id=corr,
                        now=now_value,
                        remember=_remember,
                    )
                    chain_id = None
                    status = "ACTIVE"
                    delivery_state = "DELIVERED"
                    activated_at = now_iso
                else:
                    starter = chain_starter or self._chain_start
                    started = start_system_chain(
                        starter=starter,
                        news_service=self._news,
                        content=content,
                        kind_key=kind_key,
                        actor=player,
                        symbols=resolved_symbols,
                        correlation_id=corr,
                        now=now_value,
                        remember=_remember,
                    )
                    card_id = str(started["card_id"])
                    chain_id = str(started["chain_id"])
                    chain_info = dict(started["chain_info"])
                    status = "ACTIVE"
                    delivery_state = "CHAIN_STARTED"
                    activated_at = None

            metadata: Dict[str, Any] = {
                "symbols": resolved_symbols,
                "content_hash": content_hash,
                "delivered_text_hash": delivered_text_hash,
                "offer_price_version": price_version,
                "shelf_item_id": str(offer["shelf_item_id"]),
                "pending_intervention": deferred_credential,
                "chain": chain_info,
                "source": offer.get("source"),
                "config_index": meta.get("config_index"),
            }
            if mode == "MANUAL" and not deferred_credential:
                metadata["allow_holder_text"] = bool(content.get("allow_holder_text", False))
            instance_row = market_db.insert_instance(
                {
                    "instance_id": instance_id,
                    "card_id": card_id,
                    "variant_id": variant_id,
                    "kind": kind_key,
                    "blueprint_id": offer.get("blueprint_id"),
                    "source": str(offer.get("source") or "test"),
                    "offer_id": str(offer["offer_id"]),
                    "shelf_item_id": str(offer["shelf_item_id"]),
                    "purchase_id": purchase_id,
                    "receipt_id": receipt_id,
                    "chain_id": chain_id,
                    "owner_id": player,
                    "status": status,
                    "delivery_mode": mode,
                    "delivery_state": delivery_state,
                    "permissions_json": rights,
                    "rights_json": rights,
                    "credential_id": None,
                    "intervention_kind": rights.get("intervention_kind"),
                    "origin": "PURCHASE",
                    "content_hash": content_hash,
                    "acquired_at": now_iso,
                    "updated_at": now_iso,
                    "activated_at": activated_at,
                    "last_receipt_id": receipt_id,
                    "metadata_json": metadata,
                }
            )
            if rights.get("intervene") and rights.get("intervention_kind") and not deferred_credential:
                credential_id = f"wi:{instance_id}"
                issue_credential(
                    credential_id=credential_id,
                    kind=INTERVENTION_CREDENTIAL_KIND,
                    issuer_id="system",
                    holder_id=player,
                    subject_id=instance_id,
                    event_id=f"market:issue:{instance_id}",
                    actor_id="system",
                    metadata={
                        "instance_id": instance_id,
                        "card_id": card_id,
                        "offer_id": str(offer["offer_id"]),
                        "intervention_kind": rights.get("intervention_kind"),
                    },
                    now=now_value,
                )
                market_db.update_instance(instance_id, credential_id=credential_id, updated_at=now_iso)
            effective = effective_rights(market_db.get_instance(instance_id) or instance_row)
            receipt_payload = {
                "purchase_id": purchase_id,
                "receipt_id": receipt_id,
                "buyer_user_id": player,
                "offer_id": str(offer["offer_id"]),
                "shelf_item_id": str(offer["shelf_item_id"]),
                "kind": kind_key,
                "blueprint_id": offer.get("blueprint_id"),
                "delivery_mode": mode,
                "price_cash": server_price,
                "price_version": price_version,
                "expected_price_cash": float(expected_price_cash) if expected_price_cash is not None else None,
                "max_price_cash": max_price_cash,
                "price_cash_budget": price_cash,
                "card_id": card_id,
                "variant_id": variant_id,
                "chain_id": chain_id,
                "chain": chain_info,
                "instance_id": instance_id,
                "status": status,
                "delivery_state": delivery_state,
                "delivery_id": delivery_id,
                "ownership": {"card_id": card_id, "owner_id": player},
                "rights": effective,
                "content_hash": content_hash,
                "delivered_text_hash": delivered_text_hash,
                "consumed_cash": server_price,
                "created_at": now_iso,
            }
            market_db.insert_receipt(
                receipt_type="PURCHASE",
                actor_id=player,
                subject_id=instance_id,
                offer_id=str(offer["offer_id"]),
                instance_id=instance_id,
                card_id=card_id,
                correlation_id=str(corr),
                payload=receipt_payload,
                created_at=now_iso,
                receipt_id=receipt_id,
            )
            market_db.insert_inventory_event(
                instance_id=instance_id,
                event_type="INSTANCE_CREATED",
                actor_id=player,
                from_owner_id=None,
                to_owner_id=player,
                occurred_at=now_iso,
                receipt_id=receipt_id,
                payload={
                    "purchase_id": purchase_id,
                    "offer_id": str(offer["offer_id"]),
                    "shelf_item_id": str(offer["shelf_item_id"]),
                    "price_cash": server_price,
                    "price_version": price_version,
                    "delivery_mode": mode,
                    "delivery_state": delivery_state,
                    "delivered": delivery_id is not None,
                    "delivery_id": delivery_id,
                    "variant_id": variant_id,
                    "chain_id": chain_id,
                    "content_hash": content_hash,
                    "delivered_text_hash": delivered_text_hash,
                    "rights": effective,
                },
            )
            if broadcast_sink is not None:
                broadcast_sink.extend(events)

            delivery_block: Dict[str, Any] = {
                "delivered": delivery_id is not None,
                "delivery_id": delivery_id,
                "delivery_state": delivery_state,
            }
            if mode == "MANUAL":
                delivery_block["reason"] = "MANUAL_PENDING_ACTIVATION"
            elif delivery_state == "CHAIN_STARTED":
                delivery_block["reason"] = "AUTO_CHAIN_STARTED"
            response = {
                "kind": kind_key,
                "buyer_user_id": player,
                "offer_id": str(offer["offer_id"]),
                "shelf_item_id": str(offer["shelf_item_id"]),
                "price_cash": server_price,
                "charged_cash": server_price,
                "price_version": price_version,
                "delivery_mode": mode,
                "card_id": card_id,
                "variant_id": variant_id,
                "chain_id": chain_id,
                "instance_id": instance_id,
                "purchase_id": purchase_id,
                "receipt_id": receipt_id,
                "status": status,
                "delivery_state": delivery_state,
                "delivery": delivery_block,
                "ownership": {"card_id": card_id, "owner_id": player},
                "rights": effective,
                "permissions": effective,
                "content_hash": content_hash,
                "delivered_text_hash": delivered_text_hash,
                "text": text if (mode == "IMMEDIATE" or (mode == "AUTO_CHAIN" and nodes)) else None,
                "chain": chain_info,
                "credential_id": credential_id,
                "intervention_kind": rights.get("intervention_kind"),
                "receipt": receipt_payload,
            }
            return response


__all__ = [
    "DELIVERY_MODES",
    "INTERVENTION_CREDENTIAL_KIND",
    "MarketError",
    "NewsMarketService",
    "atomic_market_write",
    "effective_rights",
    "ensure_actor_can_act",
    "format_text",
    "iso_utc",
    "json_load",
    "norm_actor",
    "normalize_rights",
    "normalize_symbols",
    "now_dt",
    "sha256_payload",
    "sha256_text",
]
