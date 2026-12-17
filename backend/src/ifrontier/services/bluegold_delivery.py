"""Idempotent news delivery for the blue-gold scenario (设计/15 §2 D, §3).

The scenario emits a small, fixed set of news cards (public tender, seat
briefs, broker warning, external receipts, public notice, quote result,
closing result and personal reviews).  A retry after an interrupted
``start`` / ``resolve_external`` / ``next_day`` must reuse the same card,
variant, broadcast and per-recipient delivery instead of creating duplicates
and occupying twice the inbox/slot count.

This module is deliberately narrow: it is **not** a generic messaging
framework.  It gives each fixed scenario message step a stable business
correlation id derived from the scenario id and the card identity, and tries
to recover an already completed step from, in order:

1. the persisted scenario state's ``news`` map (legacy/old state),
2. existing ``news.card_created`` / ``news.variant_emitted`` /
   ``news.broadcasted`` / ``news.delivered`` events under that stable
   correlation id (event recovery when the state map is stale or missing),
3. the row's own business identity (``truth_payload`` scenario + card key,
   deterministic text, ``find_delivery`` and any broadcast event for the
   variant), which recovers an in-flight crash that happened before this
   helper existed.

Card, variant, broadcast and per-recipient delivery creation is wrapped in a
short write transaction (``step_transaction``): the first statement takes
SQLite's write lock, so a concurrent duplicate request waits and then sees the
committed event instead of creating the same step twice.  The transaction is
per step, never around the whole scenario.
"""
from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Dict, Iterator, List, Optional, Tuple

from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite.db import get_connection, is_transaction_active, transaction
from ifrontier.infra.sqlite.event_store import SqliteEventStore, StoredEvent
from ifrontier.services.news import NewsService

from .bluegold_rules import SCENARIO_KEY

_CORR_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "ifrontier:bluegold:delivery")

# Stored event types are ``EventType.NEWS_CARD_CREATED`` (``str(EventType.X)``)
# while other writers use the canonical ``news.card_created`` value.  Normalize
# both spellings to one underscore key before comparing.
_EVENT_CARD_CREATED = "news_card_created"
_EVENT_VARIANT_EMITTED = "news_variant_emitted"
_EVENT_BROADCASTED = "news_broadcasted"
_EVENT_DELIVERED = "news_delivered"


def _event_kind(raw: Any) -> str:
    text = str(raw or "").strip()
    if text.startswith("EventType."):
        text = text[len("EventType.") :]
    return text.lower().replace(".", "_")


def _corr(*parts: Any) -> uuid.UUID:
    return uuid.uuid5(_CORR_NAMESPACE, "|".join(str(part) for part in parts))


def card_correlation_id(scenario_id: str, card_key: str) -> uuid.UUID:
    return _corr("news", scenario_id, card_key, "card")


def variant_correlation_id(
    scenario_id: str, card_key: str, variant_key: str
) -> uuid.UUID:
    return _corr("news", scenario_id, card_key, "variant", variant_key)


def broadcast_correlation_id(
    scenario_id: str, card_key: str, variant_key: str
) -> uuid.UUID:
    return _corr("news", scenario_id, card_key, "broadcast", variant_key)


def delivery_correlation_id(
    scenario_id: str,
    card_key: str,
    variant_key: str,
    to_player_id: str,
    delivery_reason: str,
) -> uuid.UUID:
    return _corr(
        "news",
        scenario_id,
        card_key,
        "delivery",
        variant_key,
        to_player_id,
        delivery_reason,
    )


@contextmanager
def step_transaction() -> Iterator[Any]:
    """Run one idempotent step in a short write transaction.

    The first statement is a write so SQLite takes its RESERVED lock *before*
    the event/row lookups below.  A second request for the same step therefore
    waits (``busy_timeout``) and then observes the committed card, variant,
    delivery or broadcast instead of racing past an empty lookup.

    When the caller already owns a transaction (``next_day`` publishes its
    final messages inside one), the step simply joins it; the caller decides
    commit/rollback.  No long-lived scenario transaction or global lock is
    created here.
    """
    if is_transaction_active():
        yield get_connection()
        return
    with transaction() as conn:
        conn.execute("UPDATE game_meta SET value = value WHERE key = ?", (SCENARIO_KEY,))
        yield conn


class BlueGoldDelivery:
    """Stable, recoverable delivery steps over the existing ``NewsService``."""

    def __init__(self, *, news: NewsService, event_store: SqliteEventStore) -> None:
        self._news = news
        self._event_store = event_store

    # -- event / row probes ------------------------------------------------

    def _events(self, corr: uuid.UUID) -> List[StoredEvent]:
        return self._event_store.list_by_correlation_id(corr, limit=10000)

    @staticmethod
    def _state_news_map(state: Dict[str, Any]) -> Dict[str, Any]:
        news_map = state.get("news")
        if not isinstance(news_map, dict):
            news_map = {}
            state["news"] = news_map
        return news_map

    @staticmethod
    def _state_card_id(state: Dict[str, Any], card_key: str) -> Optional[str]:
        news_map = state.get("news") if isinstance(state.get("news"), dict) else {}
        mapped = news_map.get(f"{card_key}_card")
        if mapped is None:
            return None
        text = str(mapped)
        return text or None

    def _card_event_id(self, corr: uuid.UUID) -> Optional[str]:
        for event in self._events(corr):
            if _event_kind(event.event_type) != _EVENT_CARD_CREATED:
                continue
            card_id = str((event.payload or {}).get("card_id") or "")
            if card_id:
                return card_id
        return None

    def _legacy_card_id(self, scenario_id: str, card_key: str) -> Optional[str]:
        row = get_connection().execute(
            "SELECT card_id FROM news WHERE variant_id IS NULL "
            "AND json_extract(truth_payload_json, '$.scenario_id') = ? "
            "AND json_extract(truth_payload_json, '$.card_key') = ? "
            "ORDER BY rowid ASC LIMIT 1",
            (str(scenario_id), str(card_key)),
        ).fetchone()
        if row is None:
            return None
        return str(row["card_id"] or "") or None

    def _existing_card_id(
        self, state: Dict[str, Any], scenario_id: str, card_key: str
    ) -> Optional[str]:
        mapped = self._state_card_id(state, card_key)
        if mapped and news_db.get_main_card(mapped) is not None:
            return mapped
        from_event = self._card_event_id(card_correlation_id(scenario_id, card_key))
        if from_event and news_db.get_main_card(from_event) is not None:
            return from_event
        legacy = self._legacy_card_id(scenario_id, card_key)
        if legacy and news_db.get_main_card(legacy) is not None:
            return legacy
        return None

    def _variant_event_id(
        self, corr: uuid.UUID, card_id: str
    ) -> Optional[str]:
        for event in self._events(corr):
            if _event_kind(event.event_type) != _EVENT_VARIANT_EMITTED:
                continue
            payload = event.payload or {}
            variant_id = str(payload.get("variant_id") or "")
            if not variant_id:
                continue
            if str(payload.get("card_id") or "") not in {"", str(card_id)}:
                continue
            row = news_db.get_variant(variant_id)
            if row is not None and str(row.get("card_id") or "") == str(card_id):
                return variant_id
        return None

    def _legacy_variant_id(
        self, card_id: str, variant_key: str, expected_text: str
    ) -> Optional[str]:
        rows = get_connection().execute(
            "SELECT variant_id, text FROM news WHERE card_id = ? AND variant_id IS NOT NULL "
            "ORDER BY rowid ASC",
            (str(card_id),),
        ).fetchall()
        for row in rows:
            if str(row["text"] or "") == str(expected_text):
                return str(row["variant_id"] or "") or None
        return None

    def _state_variant_id(
        self,
        state: Dict[str, Any],
        card_key: str,
        variant_key: str,
        card_id: str,
        single_private: bool,
    ) -> Optional[str]:
        news_map = state.get("news") if isinstance(state.get("news"), dict) else {}
        candidates: List[Any] = []
        variants = news_map.get(f"{card_key}_variants")
        if isinstance(variants, dict):
            candidates.append(variants.get(variant_key))
        if variant_key == "public":
            candidates.append(news_map.get(f"{card_key}_variant"))
        elif single_private:
            # The warning card was historically stored as ``warning_variant``.
            candidates.append(news_map.get(f"{card_key}_variant"))
        for candidate in candidates:
            if not candidate:
                continue
            variant_id = str(candidate)
            row = news_db.get_variant(variant_id)
            if row is not None and str(row.get("card_id") or "") == str(card_id):
                return variant_id
        return None

    def _existing_variant_id(
        self,
        state: Dict[str, Any],
        scenario_id: str,
        card_key: str,
        card_id: str,
        variant_key: str,
        expected_text: str,
        single_private: bool,
    ) -> Optional[str]:
        mapped = self._state_variant_id(
            state, card_key, variant_key, card_id, single_private
        )
        if mapped:
            return mapped
        from_event = self._variant_event_id(
            variant_correlation_id(scenario_id, card_key, variant_key), card_id
        )
        if from_event:
            return from_event
        legacy = self._legacy_variant_id(card_id, variant_key, expected_text)
        if legacy:
            return legacy
        return None

    @staticmethod
    def _delivery_row_exists(delivery_id: str) -> bool:
        row = get_connection().execute(
            "SELECT 1 FROM news_deliveries WHERE delivery_id = ? LIMIT 1",
            (str(delivery_id),),
        ).fetchone()
        return row is not None

    def _delivery_event_id(
        self,
        corr: uuid.UUID,
        *,
        variant_id: str,
        to_player_id: str,
        from_actor_id: str,
        delivery_reason: str,
    ) -> Optional[str]:
        for event in self._events(corr):
            if _event_kind(event.event_type) != _EVENT_DELIVERED:
                continue
            payload = event.payload or {}
            if str(payload.get("variant_id") or "") != str(variant_id):
                continue
            if str(payload.get("to_player_id") or "") != str(to_player_id):
                continue
            if str(payload.get("from_actor_id") or "") != str(from_actor_id):
                continue
            if str(payload.get("delivery_reason") or "") != str(delivery_reason):
                continue
            delivery_id = str(payload.get("delivery_id") or "")
            if delivery_id and self._delivery_row_exists(delivery_id):
                return delivery_id
        return None

    def _existing_delivery_id(
        self,
        scenario_id: str,
        *,
        card_key: str,
        variant_key: str,
        variant_id: str,
        to_player_id: str,
        from_actor_id: str,
        delivery_reason: str,
    ) -> Optional[str]:
        corr = delivery_correlation_id(
            scenario_id, card_key, variant_key, to_player_id, delivery_reason
        )
        from_event = self._delivery_event_id(
            corr,
            variant_id=variant_id,
            to_player_id=to_player_id,
            from_actor_id=from_actor_id,
            delivery_reason=delivery_reason,
        )
        if from_event:
            return from_event
        row = news_db.find_delivery(
            variant_id=variant_id,
            to_player_id=to_player_id,
            from_actor_id=from_actor_id,
            delivery_reason=delivery_reason,
        )
        if row is not None:
            delivery_id = str(row.get("delivery_id") or "")
            if delivery_id and self._delivery_row_exists(delivery_id):
                return delivery_id
        return None

    def _existing_broadcast_id(
        self, scenario_id: str, card_key: str, variant_key: str, variant_id: str
    ) -> Optional[str]:
        corr = broadcast_correlation_id(scenario_id, card_key, variant_key)
        for event in self._events(corr):
            if _event_kind(event.event_type) != _EVENT_BROADCASTED:
                continue
            payload = event.payload or {}
            if str(payload.get("variant_id") or "") == str(variant_id):
                return str(payload.get("broadcast_id") or "") or "broadcast"
        # Legacy/in-flight recovery: a broadcast event for this variant written
        # with a random correlation id (old code).  Its presence means every
        # recipient delivery was committed before the event, so skip re-sending.
        row = get_connection().execute(
            "SELECT 1 FROM events WHERE "
            "event_type IN ('news.broadcasted', 'EventType.NEWS_BROADCASTED') "
            "AND json_extract(payload_json, '$.variant_id') = ? LIMIT 1",
            (str(variant_id),),
        ).fetchone()
        if row is not None:
            return "broadcast"
        return None

    # -- idempotent step ensure-ers ---------------------------------------

    def _ensure_card(
        self,
        *,
        state: Dict[str, Any],
        scenario_id: str,
        card_key: str,
        kind: str,
        actor_id: str,
        at: datetime,
        public: bool,
    ) -> str:
        existing = self._existing_card_id(state, scenario_id, card_key)
        if existing:
            return existing
        corr = card_correlation_id(scenario_id, card_key)
        with step_transaction():
            existing = self._existing_card_id(state, scenario_id, card_key)
            if existing:
                return existing
            card_id, _ = self._news.create_card(
                kind=kind,
                image_anchor_id=None,
                image_uri=None,
                truth_payload={
                    "scenario_id": str(scenario_id),
                    "public": bool(public),
                    "card_key": str(card_key),
                },
                symbols=[],
                tags=["bluegold", str(card_key)],
                actor_id=actor_id,
                correlation_id=corr,
                now=at,
            )
            if not card_id:
                raise ValueError("news card creation returned no identity")
            return str(card_id)

    def _ensure_variant(
        self,
        *,
        state: Dict[str, Any],
        scenario_id: str,
        card_key: str,
        card_id: str,
        variant_key: str,
        text: str,
        author_id: str,
        at: datetime,
        single_private: bool,
    ) -> str:
        existing = self._existing_variant_id(
            state,
            scenario_id,
            card_key,
            card_id,
            variant_key,
            text,
            single_private,
        )
        if existing:
            return existing
        corr = variant_correlation_id(scenario_id, card_key, variant_key)
        with step_transaction():
            existing = self._existing_variant_id(
                state,
                scenario_id,
                card_key,
                card_id,
                variant_key,
                text,
                single_private,
            )
            if existing:
                return existing
            variant_id, _ = self._news.emit_variant(
                card_id=card_id,
                author_id=author_id,
                text=text,
                correlation_id=corr,
                now=at,
            )
            if not variant_id:
                raise ValueError("news variant emission returned no identity")
            return str(variant_id)

    def _ensure_delivery(
        self,
        *,
        scenario_id: str,
        card_key: str,
        variant_key: str,
        variant_id: str,
        to_player_id: str,
        from_actor_id: str,
        delivery_reason: str,
        at: datetime,
    ) -> str:
        existing = self._existing_delivery_id(
            scenario_id,
            card_key=card_key,
            variant_key=variant_key,
            variant_id=variant_id,
            to_player_id=to_player_id,
            from_actor_id=from_actor_id,
            delivery_reason=delivery_reason,
        )
        if existing:
            return existing
        corr = delivery_correlation_id(
            scenario_id, card_key, variant_key, to_player_id, delivery_reason
        )
        with step_transaction():
            existing = self._existing_delivery_id(
                scenario_id,
                card_key=card_key,
                variant_key=variant_key,
                variant_id=variant_id,
                to_player_id=to_player_id,
                from_actor_id=from_actor_id,
                delivery_reason=delivery_reason,
            )
            if existing:
                return existing
            delivery_id, _ = self._news.deliver_variant(
                variant_id=variant_id,
                to_player_id=to_player_id,
                from_actor_id=from_actor_id,
                visibility_level="PRIVATE",
                delivery_reason=delivery_reason,
                correlation_id=corr,
                now=at,
            )
            if not delivery_id:
                raise ValueError("news delivery returned no identity")
            return str(delivery_id)

    def _ensure_broadcast(
        self,
        *,
        scenario_id: str,
        card_key: str,
        variant_key: str,
        variant_id: str,
        channel: str,
        visibility_level: str,
        actor_id: str,
        at: datetime,
    ) -> None:
        existing = self._existing_broadcast_id(
            scenario_id, card_key, variant_key, variant_id
        )
        if existing:
            return
        corr = broadcast_correlation_id(scenario_id, card_key, variant_key)
        with step_transaction():
            existing = self._existing_broadcast_id(
                scenario_id, card_key, variant_key, variant_id
            )
            if existing:
                return
            self._news.broadcast_variant(
                variant_id=variant_id,
                channel=channel,
                visibility_level=visibility_level,
                actor_id=actor_id,
                correlation_id=corr,
                now=at,
            )

    # -- the two scenario-facing shapes -----------------------------------

    def public_news(
        self,
        *,
        scenario_id: str,
        state: Dict[str, Any],
        kind: str,
        text: str,
        actor_id: str,
        at: datetime,
        card_key: str,
    ) -> Tuple[str, str]:
        """Ensure one public card + variant + broadcast, then map them in state."""
        news_map = self._state_news_map(state)
        card_id = self._ensure_card(
            state=state,
            scenario_id=scenario_id,
            card_key=card_key,
            kind=kind,
            actor_id=actor_id,
            at=at,
            public=True,
        )
        news_map[f"{card_key}_card"] = card_id
        variant_id = self._ensure_variant(
            state=state,
            scenario_id=scenario_id,
            card_key=card_key,
            card_id=card_id,
            variant_key="public",
            text=text,
            author_id=actor_id,
            at=at,
            single_private=False,
        )
        news_map[f"{card_key}_variant"] = variant_id
        self._ensure_broadcast(
            scenario_id=scenario_id,
            card_key=card_key,
            variant_key="public",
            variant_id=variant_id,
            channel="public",
            visibility_level="PUBLIC",
            actor_id=actor_id,
            at=at,
        )
        return card_id, variant_id

    def private_news(
        self,
        *,
        scenario_id: str,
        state: Dict[str, Any],
        kind: str,
        card_key: str,
        texts: Dict[str, str],
        recipients: Dict[str, str],
        actor_id: str,
        at: datetime,
        delivery_reason: str,
    ) -> Dict[str, str]:
        """Ensure one private card, one variant per role and each delivery.

        Every completed role's card/variant/delivery is recovered on retry, so
        an interruption between recipients only fills in the missing ones.
        """
        news_map = self._state_news_map(state)
        card_id = self._ensure_card(
            state=state,
            scenario_id=scenario_id,
            card_key=card_key,
            kind=kind,
            actor_id=actor_id,
            at=at,
            public=False,
        )
        news_map[f"{card_key}_card"] = card_id
        single_private = len(texts) == 1
        variants: Dict[str, str] = {}
        for role, text in texts.items():
            if role not in recipients:
                raise ValueError(f"missing recipient for blue-gold role {role!r}")
            variant_id = self._ensure_variant(
                state=state,
                scenario_id=scenario_id,
                card_key=card_key,
                card_id=card_id,
                variant_key=role,
                text=text,
                author_id=actor_id,
                at=at,
                single_private=single_private,
            )
            variants[role] = variant_id
            self._ensure_delivery(
                scenario_id=scenario_id,
                card_key=card_key,
                variant_key=role,
                variant_id=variant_id,
                to_player_id=str(recipients[role]),
                from_actor_id=actor_id,
                delivery_reason=delivery_reason,
                at=at,
            )
        news_map[f"{card_key}_variants"] = variants
        return variants
