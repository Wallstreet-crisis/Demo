from __future__ import annotations

import json
import random
import sqlite3
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional
from uuid import UUID, uuid4

from ifrontier.domain.events.envelope import EventActor, EventEnvelope, EventEnvelopeJson
from ifrontier.domain.events.payloads import (
    NewsBroadcastedPayload,
    NewsCardCreatedPayload,
    NewsDeliveredPayload,
    NewsOwnershipGrantedPayload,
    NewsOwnershipTransferredPayload,
    NewsVariantEmittedPayload,
    NewsVariantMutatedPayload,
)
from ifrontier.domain.events.types import EventType
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import news_issuance as issuance_db
from ifrontier.infra.sqlite import news_mutation as mutation_db
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.infra.sqlite.schema_guard import SchemaNotInitializedError
from ifrontier.services.news_access import (
    can_publicly_disclose_variant,
    can_read_variant,
    card_owner_row,
    is_formal_source_tag,
    is_trusted_system_actor,
)
from ifrontier.services.news_evidence_primitives import identities_match
from ifrontier.services.news_mutation_claims import claim_panel_text, normalize_visible_claim
from ifrontier.services.news_patch import diff_summary
from ifrontier.services.game_time import economic_now, parse_time_utc

from ifrontier.domain.news.prototypes import NewsPrototype, prototype_registry


def _resolve_now(now: datetime | str | None = None) -> datetime:
    """Economic clock for news records/events; explicit snapshots win."""
    if now is None:
        return economic_now()
    return parse_time_utc(now, name="now")


def _event_json_from_stored_row(row: Dict[str, Any]) -> EventEnvelopeJson:
    """Rebuild the replayable envelope of a previously persisted event row."""
    try:
        actor = json.loads(row.get("actor_json") or "{}")
    except (TypeError, ValueError):
        actor = None
    try:
        payload = json.loads(row.get("payload_json") or "{}")
    except (TypeError, ValueError):
        payload = {}
    return EventEnvelopeJson(
        event_id=row["event_id"],
        event_type=str(row.get("event_type") or ""),
        occurred_at=row["occurred_at"],
        correlation_id=row.get("correlation_id"),
        causation_id=row.get("causation_id"),
        actor=actor if isinstance(actor, dict) else None,
        payload=payload if isinstance(payload, dict) else {},
    )


def _card_has_formal_source(card: Any) -> bool:
    """Whether a trusted system root on this card is a formal disclosure."""
    kind = str(getattr(card, "kind", "") or "").upper()
    if kind == "DISCLOSURE":
        return True
    tags = [str(tag or "") for tag in (getattr(card, "tags", []) or [])]
    for tag in tags:
        if is_formal_source_tag(tag):
            return True
    return False


def _card_has_market_instances(card_id: str) -> bool:
    """True when the card is a black-market holding (single-owner inventory)."""
    try:
        row = get_connection().execute(
            "SELECT 1 FROM news_inventory_instances WHERE card_id = ? LIMIT 1",
            (str(card_id),),
        ).fetchone()
    except sqlite3.OperationalError:
        return False
    return row is not None


class NewsService:
    _REPEATABLE_DELIVERY_REASONS = {
        "PURCHASED",
        "PAID_PROMOTION",
    }

    def __init__(self, event_store: SqliteEventStore) -> None:
        self._event_store = event_store

    def _get_primary_blueprint(self, kind: str) -> NewsPrototype | None:
        pool = prototype_registry.find_by_kind(str(kind or "").upper())
        return pool[0] if pool else None

    def _preset_templates(self) -> Dict[str, List[str]]:
        """Deprecated: use prototype_registry instead."""
        out = {}
        for bp in prototype_registry.list_blueprints():
            out[bp.kind] = bp.templates
        return out

    def list_users(self, limit: int = 5000) -> List[str]:
        return news_db.list_all_users(limit=int(limit))

    def follow(self, *, follower_id: str, followee_id: str) -> None:
        news_db.follow(follower_id=str(follower_id), followee_id=str(followee_id))

    def _now_game_utc(self) -> datetime:
        return economic_now()

    def get_preset_news_params(self, *, kind: str, theme: str | None = None) -> Dict[str, Any]:
        kind_key = str(kind or "UNKNOWN").upper()
        
        bp = self._get_primary_blueprint(kind_key)
        ttl_seconds = (bp.default_ttl_hours * 3600) if bp else (6 * 3600)

        kind_defaults: Dict[str, Dict[str, Any]] = {
            "RUMOR": {
                "direction_weights": {"UP": 0.34, "DOWN": 0.34, "STABLE": 0.32},
                "intensity": 0.45,
                "reliability_prior": 0.42,
                "deception_risk": 0.52,
                "worldview": "cyberpunk_rumor_network",
            },
            "LEAK": {
                "direction_weights": {"UP": 0.36, "DOWN": 0.34, "STABLE": 0.30},
                "intensity": 0.52,
                "reliability_prior": 0.58,
                "deception_risk": 0.38,
                "worldview": "cyberpunk_corporate_whistle",
            },
            "ANALYST_REPORT": {
                "direction_weights": {"UP": 0.40, "DOWN": 0.30, "STABLE": 0.30},
                "intensity": 0.48,
                "reliability_prior": 0.66,
                "deception_risk": 0.22,
                "worldview": "cyberpunk_sellside_desk",
            },
            "OMEN": {
                "direction_weights": {"UP": 0.34, "DOWN": 0.34, "STABLE": 0.32},
                "intensity": 0.35,
                "reliability_prior": 0.45,
                "deception_risk": 0.45,
                "worldview": "cyberpunk_signals",
            },
            "MAJOR_EVENT": {
                "direction_weights": {"UP": 0.45, "DOWN": 0.45, "STABLE": 0.10},
                "intensity": 0.85,
                "reliability_prior": 0.95,
                "deception_risk": 0.05,
                "worldview": "cyberpunk_breaking_news",
            },
            "WORLD_EVENT": {
                "direction_weights": {"UP": 0.48, "DOWN": 0.48, "STABLE": 0.04},
                "intensity": 0.95,
                "reliability_prior": 1.0,
                "deception_risk": 0.0,
                "worldview": "cyberpunk_global_macro",
            },
        }

        res = kind_defaults.get(kind_key, kind_defaults["RUMOR"]).copy()
        res["ttl_seconds"] = ttl_seconds
        
        if bp and bp.image_pool:
            res["image_uri"] = random.choice(bp.image_pool)
            
        return res

    def get_preset_template(self, kind: str, symbols: List[str]) -> str:
        """获取预设的情报模板并填充符号"""
        bp = self._get_primary_blueprint(kind)
        if not bp:
            return f"[{kind}] 发生未知异动。"
            
        text = random.choice(bp.templates)
        symbol_str = ", ".join(symbols) if symbols else "某知名企业"
        return text.format(symbol=symbol_str)

    def get_preset_templates(self, kind: str, symbols: List[str]) -> List[str]:
        bp = self._get_primary_blueprint(kind)
        if not bp:
            return []

        symbol_str = ", ".join(symbols) if symbols else "某知名企业"
        return [str(t).format(symbol=symbol_str) for t in bp.templates]

    def broadcast_system_news(
        self,
        *,
        kind: str,
        actor_id: str,
        channel: str,
        visibility_level: str,
        truth_payload: Dict[str, Any] | None = None,
        symbols: List[str] | None = None,
        tags: List[str] | None = None,
        correlation_id: UUID | None = None,
        limit_users: int = 5000,
        now: datetime | str | None = None,
    ) -> tuple[int, EventEnvelopeJson]:
        """将系统事件发布为新闻卡片并广播给全体用户。"""
        now_dt = _resolve_now(now)
        card_id, _ = self.create_card(
            kind=kind,
            image_anchor_id=None,
            image_uri=None,
            truth_payload=truth_payload or {},
            symbols=symbols or [],
            tags=tags or [],
            actor_id=actor_id,
            correlation_id=correlation_id,
            now=now_dt,
        )
        template = self.get_preset_template(kind, symbols or [])
        variant_id, _ = self.emit_variant(
            card_id=card_id,
            author_id=actor_id,
            text=template,
            parent_variant_id=None,
            influence_cost=0.0,
            risk_roll=None,
            correlation_id=correlation_id,
            now=now_dt,
        )
        return self.broadcast_variant(
            variant_id=variant_id,
            channel=channel,
            visibility_level=visibility_level,
            actor_id=actor_id,
            limit_users=limit_users,
            correlation_id=correlation_id,
            now=now_dt,
        )

    def generate_market_shelf(
        self, 
        *, 
        player_id: str, 
        player_net_worth: float, 
        shelf_size: int = 6,
        force_refresh: bool = False,
        now: datetime | str | None = None,
    ) -> Dict[str, Any]:
        """
        为特定玩家生成/获取黑市货架商品。
        返回 {"items": [(蓝图, 价格), ...], "expires_at": ISOString}
        """
        now = _resolve_now(now)
        
        # 1. 尝试获取现有货架
        if not force_refresh:
            existing = news_db.get_market_shelf(player_id)
            if existing:
                expires_at = datetime.fromisoformat(existing["expires_at"])
                if expires_at > now:
                    # 货架未过期，还原蓝图对象
                    items = []
                    for item in existing["items"]:
                        bp = prototype_registry.get_blueprint(item["blueprint_id"])
                        if bp:
                            items.append((bp, float(item["price"])))
                    
                    if items:
                        return {"items": items, "expires_at": existing["expires_at"]}

        # 2. 生成新货架
        all_bps = prototype_registry.list_blueprints()
        if not all_bps:
            return {"items": [], "expires_at": now.isoformat()}

        # 基础权重计算
        wealth_factor = max(1.0, player_net_worth / 1000000.0)
        weighted_pool = []
        for bp in all_bps:
            w = bp.weight
            if str(getattr(bp.rarity, "value", bp.rarity)) in {"EPIC", "LEGENDARY"}:
                w *= (1.0 + 0.1 * wealth_factor)
            weighted_pool.append((bp, w))

        selected_bps: List[IntelligenceBlueprint] = []
        if weighted_pool:
            bps, weights = zip(*weighted_pool)
            chosen = random.choices(bps, weights=weights, k=shelf_size)
            selected_bps = list(chosen)

        # 价格计算
        rarity_multipliers = {
            "COMMON": 1.0,
            "UNCOMMON": 2.5,
            "RARE": 6.0,
            "EPIC": 15.0,
            "LEGENDARY": 50.0
        }
        
        final_items_for_db = []
        final_items_for_return = []
        
        for bp in selected_bps:
            base_price = float(getattr(bp, "store_price_cash", 0.0) or 2000.0)
            rarity_key = str(getattr(bp.rarity, "value", bp.rarity))
            rarity_mult = rarity_multipliers.get(rarity_key, 1.0)
            
            wealth_premium = 1.0
            if player_net_worth > 5000000:
                wealth_premium = 1.0 + (player_net_worth - 5000000) / 20000000.0
                wealth_premium = min(wealth_premium, 3.0)

            random_fluctuation = random.uniform(0.85, 1.25)
            final_price = round(base_price * rarity_mult * bp.price_modifier * wealth_premium * random_fluctuation / 100.0) * 100.0
            
            final_items_for_db.append({"blueprint_id": bp.full_id, "price": final_price})
            final_items_for_return.append((bp, final_price))
            
        # 保存到数据库
        expires_at_dt = now + timedelta(hours=1) # 默认 1 小时刷新一次
        expires_at_str = expires_at_dt.isoformat()
        news_db.save_market_shelf(player_id, final_items_for_db, expires_at_str)
        
        return {"items": final_items_for_return, "expires_at": expires_at_str}

    def create_card(
        self,
        *,
        kind: str,
        image_anchor_id: str | None,
        image_uri: str | None,
        truth_payload: Dict[str, Any] | None,
        symbols: List[str] | None,
        tags: List[str] | None,
        actor_id: str,
        rarity: str | None = None,
        correlation_id: UUID | None = None,
        parent_card_id: str | None = None,
        activation_prob: float = 1.0,
        scheduled_at: str | None = None,
        success_criteria: Dict[str, Any] | None = None,
        failure_outcome: Dict[str, Any] | None = None,
        scenario_id: str | None = None,
        now: datetime | str | None = None,
    ) -> tuple[str, EventEnvelopeJson]:
        now = _resolve_now(now)
        card_id = str(uuid4())
        bp = self._get_primary_blueprint(kind)

        # 如果没有传 rarity，尝试从 kind 的默认蓝图中获取
        if not rarity:
            if bp:
                rarity = str(getattr(bp.rarity, "value", bp.rarity))
            else:
                rarity = "COMMON"

        faction = bp.faction if bp else None
        if bp and bp.behavior_bindings:
            merged_truth = dict(truth_payload or {})
            for k, v in bp.behavior_bindings.items():
                if k not in merged_truth:
                    merged_truth[k] = v
            truth_payload = merged_truth

        news_db.save_news(
            card_id=card_id,
            kind=kind,
            publisher_id=actor_id,
            image_anchor_id=image_anchor_id,
            image_uri=image_uri,
            truth_payload=truth_payload,
            symbols=symbols or [],
            tags=tags or [],
            rarity=rarity,
            faction=faction,
            parent_card_id=parent_card_id,
            activation_prob=activation_prob,
            scheduled_at=scheduled_at,
            success_criteria=success_criteria,
            failure_outcome=failure_outcome,
            scenario_id=scenario_id,
            published_at=now.isoformat(),
        )

        payload = NewsCardCreatedPayload(
            card_id=card_id,
            kind=kind,
            image_anchor_id=image_anchor_id,
            image_uri=image_uri,
            truth_payload=truth_payload,
            symbols=symbols or [],
            tags=tags or [],
            created_at=now,
        )
        # Note: NewsCardCreatedPayload may need rarity if events need it, 
        # but db persistence is the priority for now.
        envelope = EventEnvelope[NewsCardCreatedPayload](
            event_type=EventType.NEWS_CARD_CREATED,
            occurred_at=now,
            correlation_id=correlation_id or uuid4(),
            actor=EventActor(user_id=actor_id),
            payload=payload,
        )
        event_json = EventEnvelopeJson.from_envelope(envelope)
        self._event_store.append(event_json)
        return card_id, event_json

    def emit_variant(
        self,
        *,
        card_id: str,
        author_id: str,
        text: str,
        parent_variant_id: str | None = None,
        influence_cost: float = 0.0,
        risk_roll: Dict[str, Any] | None = None,
        correlation_id: UUID | None = None,
        now: datetime | str | None = None,
        visible_claim: Dict[str, Any] | None = None,
        issuance: Dict[str, Any] | None = None,
    ) -> tuple[str, EventEnvelopeJson]:
        now = _resolve_now(now)
        variant_id = str(uuid4())

        card = news_db.get_news(card_id=card_id, variant_id=None)
        if card is None:
            raise ValueError("card not found")

        # A version emitted with a parent is a derived version; its depth must
        # follow the chain (design 22: no zero-depth parent links).  Ordinary
        # ownership transfer never reaches this path and never changes depth.
        mutation_depth = 0
        if parent_variant_id:
            parent = news_db.get_variant(parent_variant_id)
            if parent is None or str(parent.get("card_id") or "") != str(card_id):
                raise ValueError("parent variant not found")
            mutation_depth = int(parent.get("mutation_depth") or 0) + 1

        normalized_claim = normalize_visible_claim(visible_claim) if visible_claim is not None else None

        news_db.save_news(
            card_id=card_id,
            variant_id=variant_id,
            kind=card.kind,
            text=text,
            author_id=author_id,
            parent_variant_id=parent_variant_id,
            mutation_depth=mutation_depth,
            influence_cost=float(influence_cost),
            risk_roll=risk_roll,
            published_at=now.isoformat(),
        )
        if normalized_claim is not None:
            mutation_db.save_claim(
                variant_id,
                str(card_id),
                normalized_claim["claim"],
                normalized_claim["claim_text"],
                normalized_claim["claim_digest"],
            )

        # Formal issuance credential: bound to this exact version.  Explicit
        # trusted publishers (company/world disclosures) pass their source
        # metadata; a trusted system root on a formal-disclosure card gets a
        # generic system issuance.  Player derivatives/copies never reach this
        # branch (parent link or non-trusted author), so they cannot inherit a
        # formal seal by copying text, tags or card kind.
        issuance_meta = dict(issuance) if isinstance(issuance, dict) else None
        explicit_issuance = issuance_meta is not None
        if explicit_issuance and not is_trusted_system_actor(author_id):
            raise ValueError("formal issuance requires a trusted issuer")
        if issuance_meta is None and parent_variant_id is None and is_trusted_system_actor(author_id):
            if _card_has_formal_source(card):
                tags = [str(tag or "") for tag in (getattr(card, "tags", []) or [])]
                formal_tags = sorted(
                    tag
                    for tag in tags
                    if is_formal_source_tag(tag)
                )
                issuance_meta = {
                    "issuer_kind": "SYSTEM",
                    "source_type": "system_disclosure",
                    "source_ref": str(card_id),
                    "scope": {
                        "card_kind": str(getattr(card, "kind", "") or "").upper(),
                        "formal_tags": formal_tags,
                    },
                }
        if issuance_meta is not None:
            try:
                issuance_db.record_issuance(
                    variant_id=variant_id,
                    card_id=str(card_id),
                    issuer_id=str(author_id),
                    issuer_kind=str(issuance_meta.get("issuer_kind") or "SYSTEM"),
                    source_type=str(issuance_meta.get("source_type") or "system_disclosure"),
                    source_ref=issuance_meta.get("source_ref"),
                    scope=issuance_meta.get("scope") if isinstance(issuance_meta.get("scope"), dict) else {},
                    issued_at=str(issuance_meta.get("issued_at") or now.isoformat()),
                    content_digest=issuance_meta.get("content_digest"),
                    supersedes_variant_id=issuance_meta.get("supersedes_variant_id"),
                    corrects_variant_id=issuance_meta.get("corrects_variant_id"),
                    attributes=issuance_meta.get("attributes")
                    if isinstance(issuance_meta.get("attributes"), dict)
                    else {},
                )
            except SchemaNotInitializedError:
                # Legacy rooms/tests that never ran init_schema: no formal
                # credential is issued rather than failing the emit.  Explicit
                # publishers still fail loudly.
                if explicit_issuance:
                    raise

        payload = NewsVariantEmittedPayload(
            card_id=card_id,
            variant_id=variant_id,
            parent_variant_id=parent_variant_id,
            author_id=author_id,
            text=text,
            influence_cost=float(influence_cost),
            risk_roll=risk_roll,
            created_at=now,
        )
        envelope = EventEnvelope[NewsVariantEmittedPayload](
            event_type=EventType.NEWS_VARIANT_EMITTED,
            occurred_at=now,
            correlation_id=correlation_id or uuid4(),
            actor=EventActor(user_id=author_id),
            payload=payload,
        )
        event_json = EventEnvelopeJson.from_envelope(envelope)
        self._event_store.append(event_json)
        return variant_id, event_json

    def mutate_variant(
        self,
        *,
        parent_variant_id: str,
        editor_id: str,
        new_text: str,
        influence_cost: float = 0.0,
        risk_roll: Dict[str, Any] | None = None,
        correlation_id: UUID | None = None,
        now: datetime | str | None = None,
        visible_claim: Dict[str, Any] | None = None,
        version_meta: Dict[str, Any] | None = None,
    ) -> tuple[str, EventEnvelopeJson]:
        """Low-level append-only mutation.

        This helper is for trusted internal callers (evidence/scenario tests,
        the billing service).  Player-facing routes must go through
        ``services.news_mutation.NewsMutationService`` which enforces read
        permission, visible-diff pricing, quotes and cumulative billing.
        """
        now = _resolve_now(now)
        new_variant_id = str(uuid4())

        parent = news_db.get_variant(parent_variant_id)
        if parent is None or not parent.get("card_id"):
            raise ValueError("parent variant not found")

        card_id = str(parent["card_id"])
        card = news_db.get_news(card_id=card_id, variant_id=None)
        if card is None:
            raise ValueError("card not found")
        # Depth increases by 1
        new_depth = int(parent.get("mutation_depth", 0)) + 1
        normalized_claim = normalize_visible_claim(visible_claim) if visible_claim is not None else None

        if version_meta is None:
            summary = diff_summary(str(parent.get("text") or ""), new_text)
            meta: Dict[str, Any] = {
                "edit_units": int(summary["edit_units"]),
                "diff_digest": str(summary["digest"]),
                "diff_json": json.dumps(summary, ensure_ascii=False),
                "units_before": 0,
                "units_after": 0,
                "cost_cents": 0,
                "pricing_json": "{}",
                "quote_id": None,
            }
        else:
            meta = dict(version_meta)

        news_db.save_news(
            card_id=card_id,
            variant_id=new_variant_id,
            kind=card.kind,
            text=new_text,
            author_id=editor_id,
            parent_variant_id=parent_variant_id,
            mutation_depth=new_depth,
            influence_cost=float(influence_cost),
            risk_roll=risk_roll,
            published_at=now.isoformat(),
        )
        if normalized_claim is not None:
            mutation_db.save_claim(
                new_variant_id,
                card_id,
                normalized_claim["claim"],
                normalized_claim["claim_text"],
                normalized_claim["claim_digest"],
            )
        payload = NewsVariantMutatedPayload(
            card_id=card_id,
            new_variant_id=new_variant_id,
            parent_variant_id=parent_variant_id,
            editor_id=editor_id,
            new_text=new_text,
            influence_cost=float(influence_cost),
            risk_roll=risk_roll,
            mutated_at=now,
        )
        envelope = EventEnvelope[NewsVariantMutatedPayload](
            event_type=EventType.NEWS_VARIANT_MUTATED,
            occurred_at=now,
            correlation_id=correlation_id or uuid4(),
            actor=EventActor(user_id=editor_id),
            payload=payload,
        )
        event_json = EventEnvelopeJson.from_envelope(envelope)
        self._event_store.append(event_json)
        mutation_db.save_version_meta(
            variant_id=new_variant_id,
            source_id=card_id,
            parent_variant_id=parent_variant_id,
            editor_id=str(editor_id),
            depth=new_depth,
            edit_units=int(meta.get("edit_units") or 0),
            diff_digest=str(meta.get("diff_digest") or ""),
            diff_json=str(meta.get("diff_json") or "{}"),
            units_before=int(meta.get("units_before") or 0),
            units_after=int(meta.get("units_after") or 0),
            cost_cents=int(meta.get("cost_cents") or 0),
            pricing_json=str(meta.get("pricing_json") or "{}"),
            quote_id=meta.get("quote_id"),
            created_at=now.isoformat(),
        )
        return new_variant_id, event_json

    def deliver_variant(
        self,
        *,
        variant_id: str,
        to_player_id: str,
        from_actor_id: str,
        visibility_level: str,
        delivery_reason: str,
        correlation_id: UUID | None = None,
        now: datetime | str | None = None,
    ) -> tuple[str | None, EventEnvelopeJson | None]:
        now = _resolve_now(now)

        variant = news_db.get_variant(variant_id)
        if variant is None or not variant.get("card_id"):
            raise ValueError("variant not found")
        if not is_trusted_system_actor(from_actor_id) and not can_read_variant(
            from_actor_id, variant
        ):
            # Private forwarding is allowed for someone who can actually read
            # that exact version; a guessed variant id must not become a
            # delivery/read oracle.  Trusted scenario/system senders bypass.
            raise ValueError("variant not accessible to sender")

        card_id = str(variant["card_id"])

        reason_key = str(delivery_reason or "").upper()
        if reason_key not in self._REPEATABLE_DELIVERY_REASONS:
            existing = news_db.find_delivery(
                variant_id=variant_id,
                to_player_id=to_player_id,
                from_actor_id=from_actor_id,
                delivery_reason=delivery_reason,
            )
            if existing is not None:
                return str(existing.get("delivery_id") or ""), None

        delivery_id = str(uuid4())

        news_db.deliver_variant(
            delivery_id=delivery_id,
            card_id=card_id,
            variant_id=variant_id,
            to_player_id=to_player_id,
            from_actor_id=from_actor_id,
            visibility_level=visibility_level,
            delivery_reason=delivery_reason,
            # Persist the same room-clock instant as the news.delivered event.
            # Inbox/guidance/lifecycle reads must agree with scheduled due work
            # even when the room clock is anchored away from wall time.
            delivered_at=now.isoformat(),
        )
        payload = NewsDeliveredPayload(
            delivery_id=delivery_id,
            card_id=card_id,
            variant_id=variant_id,
            to_player_id=to_player_id,
            from_actor_id=from_actor_id,
            visibility_level=visibility_level,
            delivery_reason=delivery_reason,
            delivered_at=now,
        )
        envelope = EventEnvelope[NewsDeliveredPayload](
            event_type=EventType.NEWS_DELIVERED,
            occurred_at=now,
            correlation_id=correlation_id or uuid4(),
            actor=EventActor(user_id=from_actor_id),
            payload=payload,
        )
        event_json = EventEnvelopeJson.from_envelope(envelope)
        self._event_store.append(event_json)
        return delivery_id, event_json

    def propagate_to_followers(
        self,
        *,
        variant_id: str,
        from_actor_id: str,
        visibility_level: str,
        spend_influence: float = 0.0,
        limit: int = 50,
        correlation_id: UUID | None = None,
        now: datetime | str | None = None,
    ) -> List[EventEnvelopeJson]:
        # v0：只做一跳传播，从 from_actor_id 投递给其 followers
        variant = news_db.get_variant(variant_id)
        if variant is None or not variant.get("card_id"):
            raise ValueError("variant not found")
        if not is_trusted_system_actor(from_actor_id) and not can_read_variant(
            from_actor_id, variant
        ):
            raise ValueError("variant not accessible to sender")
        followers = news_db.list_followers(followee_id=from_actor_id, limit=int(limit))
        now_dt = _resolve_now(now)

        delivered_events: List[EventEnvelopeJson] = []
        for to_player_id in followers:
            _delivery_id, event_json = self.deliver_variant(
                variant_id=variant_id,
                to_player_id=to_player_id,
                from_actor_id=from_actor_id,
                visibility_level=visibility_level,
                delivery_reason="SOCIAL_PROPAGATION",
                correlation_id=correlation_id,
                now=now_dt,
            )
            if event_json is not None:
                delivered_events.append(event_json)

        return delivered_events

    def list_public_variant(
        self, *, variant_id: str, actor_id: str, correlation_id: UUID | None = None,
    ) -> EventEnvelopeJson:
        """Publish a readable listing once. Never deliver, push, or enqueue reactions."""
        from ifrontier.infra.sqlite.db import transaction

        with transaction() as conn:
            variant = news_db.get_variant(variant_id)
            if not variant or not can_publicly_disclose_variant(actor_id, variant):
                raise ValueError("variant not accessible for public disclosure")
            # Do not refresh an old headline by relisting it. Broadcast events
            # have a separate correlation namespace and delivery semantics.
            existing = conn.execute(
                "SELECT * FROM events WHERE event_type = 'news.listed' "
                "AND json_extract(payload_json, '$.variant_id') = ? LIMIT 1",
                (variant_id,),
            ).fetchone()
            if existing is not None:
                return _event_json_from_stored_row(dict(existing))
            event = EventEnvelopeJson(
                event_id=uuid4(), event_type=EventType.NEWS_LISTED.value,
                occurred_at=economic_now(), correlation_id=correlation_id or uuid4(),
                actor={"user_id": actor_id},
                payload={"card_id": variant["card_id"], "variant_id": variant_id,
                         "channel": "PUBLIC_LISTING", "delivered_count": 0},
            )
            self._event_store.append(event)
            return event

    def broadcast_variant(
        self,
        *,
        variant_id: str,
        channel: str,
        visibility_level: str,
        actor_id: str,
        limit_users: int = 5000,
        correlation_id: UUID | None = None,
        now: datetime | str | None = None,
    ) -> tuple[int, EventEnvelopeJson]:
        """Broadcast a variant once per stable ``correlation_id``.

        A retry carrying the same correlation id as an already persisted
        ``news.broadcasted`` event returns that first event and its recorded
        ``delivered_count`` without adding deliveries, another event, or
        moving the public feed time.  A different correlation id is a
        legitimate replay of the broadcast.  Calls without a correlation id
        keep the historical behaviour: each call generates a fresh
        correlation id and therefore broadcasts again (deliveries still
        follow the per-recipient ``BROADCAST`` non-repeatable rule).

        Use :meth:`broadcast_variant_once` when the caller must also know
        whether this call was a no-op replay (for example to skip a
        WebSocket re-publish and bot reaction).
        """
        delivered, event_json, _replayed = self.broadcast_variant_once(
            variant_id=variant_id,
            channel=channel,
            visibility_level=visibility_level,
            actor_id=actor_id,
            limit_users=limit_users,
            correlation_id=correlation_id,
            now=now,
        )
        return delivered, event_json

    # Trusted server dispatch only. Player tools must use list_public_variant.
    def broadcast_variant_once(
        self,
        *,
        variant_id: str,
        channel: str,
        visibility_level: str,
        actor_id: str,
        limit_users: int = 5000,
        correlation_id: UUID | None = None,
        now: datetime | str | None = None,
    ) -> tuple[int, EventEnvelopeJson, bool]:
        """Like :meth:`broadcast_variant`, also returning ``replayed``.

        ``replayed`` is True only when a prior ``news.broadcasted`` event with
        the same correlation id was found and the whole broadcast was skipped.
        """
        now = _resolve_now(now)
        if correlation_id is not None:
            existing = news_db.find_broadcast_event_by_correlation(str(correlation_id))
            if existing is not None:
                event_json = _event_json_from_stored_row(existing)
                recorded = (event_json.payload or {}).get("delivered_count")
                try:
                    delivered_count = int(recorded or 0)
                except (TypeError, ValueError):
                    delivered_count = 0
                return delivered_count, event_json, True

        variant = news_db.get_variant(variant_id)
        if variant is None or not variant.get("card_id"):
            raise ValueError("variant not found")
        if not can_publicly_disclose_variant(actor_id, variant):
            # Read access alone is not public-disclosure authority: a private
            # recipient may forward privately, but must not publish someone
            # else's private version to the global feed.
            raise ValueError("variant not accessible for public disclosure")

        broadcast_id = str(uuid4())
        corr = correlation_id or uuid4()
        users = news_db.list_all_users(limit=int(limit_users))

        count = 0
        for to_player_id in users:
            _delivery_id, delivery_event = self.deliver_variant(
                variant_id=variant_id,
                to_player_id=to_player_id,
                from_actor_id=actor_id,
                visibility_level=visibility_level,
                delivery_reason="BROADCAST",
                correlation_id=corr,
                now=now,
            )
            if delivery_event is not None:
                count += 1

        variant = news_db.get_variant(variant_id)
        card_id = str((variant or {}).get("card_id") or "")

        payload = NewsBroadcastedPayload(
            broadcast_id=broadcast_id,
            card_id=card_id,
            variant_id=variant_id,
            channel=channel,
            delivered_count=count,
            broadcasted_at=now,
        )
        envelope = EventEnvelope[NewsBroadcastedPayload](
            event_type=EventType.NEWS_BROADCASTED,
            occurred_at=now,
            correlation_id=corr,
            actor=EventActor(user_id=actor_id),
            payload=payload,
        )
        event_json = EventEnvelopeJson.from_envelope(envelope)
        self._event_store.append(event_json)
        return count, event_json, False

    def list_inbox(self, *, player_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        """Player inbox projection.

        Hidden card truth and writer-supplied risk data are never returned to
        readers; free rewrite state (is this a rewritten copy, how many layers)
        and the author's *visible* claim are included instead.  Old稿/隐藏层
        content is not part of the inbox.
        """
        items = news_db.list_inbox(user_id=player_id, limit=int(limit))
        out: List[Dict[str, Any]] = []
        for raw in items:
            item = {
                key: value
                for key, value in raw.items()
                if key not in {"truth_payload", "truth_payload_json", "risk_roll", "risk_roll_json"}
            }
            depth = int(item.get("mutation_depth") or 0)
            item["is_rewritten"] = depth > 0
            item["rewrite_layers"] = depth
            item["issuance"] = "rewritten" if depth > 0 else "original_issuance"
            claim_row = mutation_db.get_claim(str(item.get("variant_id") or ""))
            item["visible_claim"] = claim_row.get("claim") if claim_row else None
            item["claim_text"] = claim_row.get("claim_text") if claim_row else ""
            item["claim_panel"] = claim_panel_text(item.get("visible_claim"))
            out.append(item)
        return out

    def get_variant_context(self, *, variant_id: str) -> Dict[str, Any] | None:
        """Reader-visible context used by robots and reader-facing tools.

        Deliberately excludes the card's hidden ``truth_payload`` (world truth,
        direction, risk data) and writer-supplied ``risk_roll``.  Only the
        visible text, visible version metadata, source identity for clustering
        and the author's public claim are exposed.
        """
        v = news_db.get_variant(variant_id)
        if v is None:
            return None
        card_id = str(v.get("card_id") or "")
        if not card_id:
            return None

        card = news_db.get_news(card_id=card_id, variant_id=None)
        if card is None:
            return None

        claim_row = mutation_db.get_claim(variant_id)
        root_variant_id = variant_id
        cursor = v
        seen = {variant_id}
        for _ in range(128):
            parent_id = str(cursor.get("parent_variant_id") or "").strip()
            if not parent_id or parent_id in seen:
                break
            parent = news_db.get_variant(parent_id)
            if parent is None:
                break
            seen.add(parent_id)
            root_variant_id = parent_id
            cursor = parent
        return {
            "variant_id": variant_id,
            "text": v.get("text") or "",
            "author_id": v.get("author_id") or "",
            "mutation_depth": int(v.get("mutation_depth") or 0),
            "symbols": card.symbols or [],
            "kind": card.kind,
            "source_id": card_id,
            "parent_variant_id": v.get("parent_variant_id"),
            "root_variant_id": root_variant_id,
            "published_at": v.get("published_at") or v.get("created_at") or "",
            "visible_claim": claim_row.get("claim") if claim_row else None,
            "claim_text": claim_row.get("claim_text") if claim_row else "",
            "claim_panel": claim_panel_text(claim_row.get("claim") if claim_row else None),
        }

    def grant_ownership(
        self,
        *,
        card_id: str,
        to_user_id: str,
        granter_id: str,
        correlation_id: UUID | None = None,
        now: datetime | str | None = None,
    ) -> EventEnvelopeJson:
        now = _resolve_now(now)
        card = news_db.get_main_card(str(card_id))
        if not is_trusted_system_actor(granter_id):
            if card is None:
                raise ValueError("card not found")
            current_owner = news_db.get_card_owner(str(card_id))
            is_owner = card_owner_row(str(card_id), granter_id) is not None
            is_publisher = bool(
                card.publisher_id and identities_match(granter_id, card.publisher_id)
            )
            initial_assignment = current_owner is None and is_publisher
            if not (is_owner or initial_assignment):
                raise ValueError(
                    "only the current owner can grant ownership"
                    if current_owner is not None
                    else "only the publisher can assign an unowned card"
                )
            if _card_has_market_instances(str(card_id)):
                raise ValueError(
                    "market holdings are single-owner; use the inventory transfer boundary"
                )
        news_db.grant_ownership(card_id=card_id, user_id=to_user_id, granter_id=granter_id)

        payload = NewsOwnershipGrantedPayload(
            card_id=card_id,
            to_user_id=to_user_id,
            granter_id=granter_id,
            granted_at=now,
        )
        envelope = EventEnvelope[NewsOwnershipGrantedPayload](
            event_type=EventType.NEWS_OWNERSHIP_GRANTED,
            occurred_at=now,
            correlation_id=correlation_id or uuid4(),
            actor=EventActor(user_id=granter_id),
            payload=payload,
        )
        event_json = EventEnvelopeJson.from_envelope(envelope)
        self._event_store.append(event_json)
        return event_json

    def transfer_ownership(
        self,
        *,
        card_id: str,
        from_user_id: str,
        to_user_id: str,
        transferred_by: str,
        correlation_id: UUID | None = None,
        now: datetime | str | None = None,
    ) -> EventEnvelopeJson:
        if from_user_id == to_user_id:
            raise ValueError("from_user_id and to_user_id must be different")
        if not is_trusted_system_actor(transferred_by) and not identities_match(
            transferred_by, from_user_id
        ):
            raise ValueError("only the current owner can transfer ownership")

        now = _resolve_now(now)
        news_db.transfer_ownership(
            card_id=card_id, from_user_id=from_user_id, to_user_id=to_user_id, transferred_by=transferred_by
        )

        payload = NewsOwnershipTransferredPayload(
            card_id=card_id,
            from_user_id=from_user_id,
            to_user_id=to_user_id,
            transferred_by=transferred_by,
            transferred_at=now,
        )
        envelope = EventEnvelope[NewsOwnershipTransferredPayload](
            event_type=EventType.NEWS_OWNERSHIP_TRANSFERRED,
            occurred_at=now,
            correlation_id=correlation_id or uuid4(),
            actor=EventActor(user_id=transferred_by),
            payload=payload,
        )
        event_json = EventEnvelopeJson.from_envelope(envelope)
        self._event_store.append(event_json)
        return event_json

    def list_owned_cards(self, *, user_id: str, limit: int = 200) -> List[str]:
        rows = news_db.list_owned_cards(user_id=user_id, limit=int(limit))
        return [str(r.get("card_id")) for r in rows if r.get("card_id")]

    def list_cards(self, limit: int = 100) -> List[Dict[str, Any]]:
        return news_db.list_all_cards(limit=limit)

    def list_variants(self, card_id: str, limit: int = 100) -> List[Dict[str, Any]]:
        return news_db.list_variants_by_card(card_id=card_id, limit=limit)

    def get_all_presets(self) -> Dict[str, List[str]]:
        return self._preset_templates()

    def ensure_bot_users(self, bot_ids: List[str]) -> None:
        """确保内置机器人在新闻用户表中存在"""
        for bot_id in bot_ids:
            news_db.create_user(bot_id)

    def init_news_seed_data(self) -> None:
        """初始化预设的新闻卡牌组"""
        if news_db.count_cards() > 0:
            return

        seeds = [
            {
                "kind": "EARNINGS",
                "symbols": ["NEURALINK"],
                "text": "Neuralink 脑机接口三期临床实验数据远超预期。",
                "truth_payload": {
                    "impact": 0.15,
                    "direction": "UP",
                    "intensity": 0.62,
                    "ttl_seconds": 5400,
                    "reliability_prior": 0.85,
                    "deception_risk": 0.12,
                    "worldview": "cyberpunk_clinical_breakthrough",
                },
            },
            {
                "kind": "MILITARY",
                "symbols": ["BLUEGOLD"],
                "text": "BlueGold 获得北方联盟 500 亿信用点防御订单。",
                "truth_payload": {
                    "impact": 0.2,
                    "direction": "UP",
                    "intensity": 0.58,
                    "ttl_seconds": 4200,
                    "reliability_prior": 0.74,
                    "deception_risk": 0.2,
                    "worldview": "cyberpunk_defense_contract",
                },
            },
            {
                "kind": "ENERGY",
                "symbols": ["MARS_GEN"],
                "text": "火星二号核聚变电站发生容器泄漏事故。",
                "truth_payload": {
                    "impact": -0.25,
                    "direction": "DOWN",
                    "intensity": 0.64,
                    "ttl_seconds": 3600,
                    "reliability_prior": 0.77,
                    "deception_risk": 0.18,
                    "worldview": "cyberpunk_infrastructure_risk",
                },
            },
            {
                "kind": "FINANCE",
                "symbols": ["CIVILBANK"],
                "text": "联邦储备局宣布将维持当前基准利率不变。",
                "truth_payload": {
                    "impact": 0.02,
                    "direction": "STABLE",
                    "intensity": 0.35,
                    "ttl_seconds": 4800,
                    "reliability_prior": 0.82,
                    "deception_risk": 0.08,
                    "worldview": "cyberpunk_policy_signal",
                },
            }
        ]

        for s in seeds:
            card_id, _ = self.create_card(
                kind=s["kind"],
                image_anchor_id=None,
                image_uri=None,
                truth_payload=s["truth_payload"],
                symbols=s["symbols"],
                tags=["seed"],
                actor_id="system"
            )
            # 默认给系统生成一个变体
            self.emit_variant(
                card_id=card_id,
                author_id="system",
                text=s["text"]
            )

    def get_preset_template(self, kind: str, symbols: List[str]) -> str:
        """获取预设的情报模板并填充符号"""
        templates = self._preset_templates()
        kind_key = kind.upper()
        pool = templates.get(kind_key, templates["RUMOR"])
        text = random.choice(pool)
        
        symbol_str = ", ".join(symbols) if symbols else "某知名企业"
        return text.format(symbol=symbol_str)

    def get_preset_templates(self, kind: str, symbols: List[str]) -> List[str]:
        templates = self._preset_templates()
        kind_key = kind.upper()
        pool = templates.get(kind_key, templates["RUMOR"])
        symbol_str = ", ".join(symbols) if symbols else "某知名企业"
        return [str(t).format(symbol=symbol_str) for t in pool]
