"""world_action.card_id package-local remapping, validation and room activation.

``world_action.card_id`` predates the world-template package format and is also
used as a raw runtime/room-known card id (for example ``scn:war:1``).  This
module pins the compatibility contract introduced for the formal-room world-war
loop:

* a package-local value such as ``war_notice`` is remapped to the package /
  room instance id in both directions;
* ``external:<id>`` becomes the raw id on materialization;
* existing raw/room-known ids (``scn:war:1``, UUIDs) are preserved;
* unknown bare local-looking ids are rejected by package validation;
* template import -> room snapshot -> black-market offer activation carries
  the remapped id, and consuming the purchased holding resolves the authored
  scenario card instead of fizzling as an unknown ref.
"""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

from market_reaction_support import card, in_room, make_account, package, query
from world_template_support import EPOCH, WorldEnv, world_env  # noqa: F401
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.services import world_template as scenario_store
from ifrontier.services import world_template_room as room_store
from ifrontier.services import world_template_templates as template_store
from ifrontier.services.world_intervention import build_world_hook
from ifrontier.services.world_template_common import (
    card_instance_id,
    materialize_world_package,
    reverse_remap_references,
)
from ifrontier.services.world_template_package import (
    normalize_world_package,
    validate_world_package,
)
from ifrontier.services.news import NewsService
from ifrontier.services.news_inventory import NewsInventoryService
from ifrontier.services.news_market import NewsMarketService


WAR_RIGHTS = {
    "hold": True,
    "resale": True,
    "cite": True,
    "verify": True,
    "disclose": True,
    "intervene": True,
    "intervention_kind": "WORLD_WAR_LAUNCH",
}


def _war_action(*, card_id: str, fact_key: str = "world:war:1:began") -> dict:
    return {
        "version": 1,
        "kind": "WORLD_WAR_LAUNCH",
        "template_key": "world-war",
        "participants": ["polity:north", "polity:south"],
        "fact_prefix": "world:war",
        "subject": "world:war",
        "scope": ["world:war"],
        "attributes": {"severity": "global"},
        "aftermath_of": "auto",
        "card_id": card_id,
        "candidate_id": "plot:war:1",
        "premises": [{"type": "fact_occurred", "fact_key": fact_key}],
        "publication": {
            "summary": "A world war has begun.",
            "kind": "WORLD_EVENT",
            "symbols": ["AAA"],
            "tags": ["world_war"],
        },
    }


def _store_item(description: str, *, card_id: str, price: float) -> dict:
    return {
        "kind": "WORLD_EVENT",
        "price_cash": price,
        "description": description,
        "requires_symbols": False,
        "trigger_mode": "IMMEDIATE",
        "tags": ["world_war"],
        "rarity": "RARE",
        "enabled": True,
        "chain_defaults": {
            "rights": dict(WAR_RIGHTS),
            "intervention_kind": "WORLD_WAR_LAUNCH",
            "world_action": _war_action(card_id=card_id),
        },
    }


def _remap_package() -> dict:
    pkg = package(
        [
            card(
                "war_notice",
                kind="WORLD_EVENT",
                text="WAR: the first world war has begun.",
                symbols=["AAA"],
                tags=["scenario", "world_war"],
                schedule_offset=60,
                world_v1={
                    "world_fact": {
                        "fact_key": "world:war:1:began",
                        "status": ["OCCURRED"],
                    }
                },
            )
        ]
    )
    pkg["news_store_items"] = [
        _store_item("remap local war authorization", card_id="war_notice", price=100.0),
        _store_item("legacy raw room card", card_id="scn:legacy:war", price=200.0),
        _store_item("explicit external card", card_id="external:legacy_room_card", price=300.0),
    ]
    return pkg


def test_local_card_ref_forward_reverse_and_validation() -> None:
    pkg = _remap_package()
    report = validate_world_package(pkg)
    assert report["ok"] is True, report["errors"]

    normalized = normalize_world_package(pkg)
    assert normalized["news_store_items"][0]["chain_defaults"]["world_action"]["card_id"] == "war_notice"
    assert normalized["news_store_items"][1]["chain_defaults"]["world_action"]["card_id"] == "scn:legacy:war"
    assert normalized["news_store_items"][2]["chain_defaults"]["world_action"]["card_id"] == "external:legacy_room_card"

    scope = "room:remap"
    materialized = materialize_world_package(
        normalized,
        scope_id=scope,
        time_base={"logical_start_utc": EPOCH.isoformat()},
        resolve_time=False,
    )
    mapped = card_instance_id(scope, "war_notice")
    items = materialized["store_items"]
    assert items[0]["chain_defaults"]["world_action"]["card_id"] == mapped
    assert items[1]["chain_defaults"]["world_action"]["card_id"] == "scn:legacy:war"
    assert items[2]["chain_defaults"]["world_action"]["card_id"] == "legacy_room_card"

    # Reverse/export maps the instance id back to the package-local id, keeps
    # raw room-known ids intact and restores the explicit external prefix.
    reversed_items = reverse_remap_references(items, {mapped: "war_notice"})
    assert reversed_items[0]["chain_defaults"]["world_action"]["card_id"] == "war_notice"
    assert reversed_items[1]["chain_defaults"]["world_action"]["card_id"] == "scn:legacy:war"
    assert reversed_items[2]["chain_defaults"]["world_action"]["card_id"] == "external:legacy_room_card"

    # Unknown bare local refs are dangling; old raw room-known ids stay valid.
    bad = _remap_package()
    bad["news_store_items"][0]["chain_defaults"]["world_action"]["card_id"] = "missing_local"
    bad_report = validate_world_package(bad)
    assert bad_report["ok"] is False
    errors = [
        e
        for e in bad_report["errors"]
        if e["code"] == "DANGLING_CARD_REFERENCE"
        and e["path"] == "news_store_items[0].chain_defaults.world_action.card_id"
    ]
    assert errors, bad_report["errors"]

    bad_type = _remap_package()
    bad_type["news_store_items"][0]["chain_defaults"]["world_action"]["card_id"] = 7
    type_report = validate_world_package(bad_type)
    assert type_report["ok"] is False
    assert any(
        e["code"] == "INVALID_WORLD_ACTION_CARD_REF"
        and e["path"] == "news_store_items[0].chain_defaults.world_action.card_id"
        for e in type_report["errors"]
    )


def test_scenario_export_roundtrip_keeps_local_world_action_ref(world_env: WorldEnv) -> None:
    pkg = _remap_package()
    scenario_id = f"scn:war-remap-{uuid4().hex[:8]}"
    imported = scenario_store.import_scenario_package(
        scenario_id, pkg, actor_id="author"
    )
    assert imported["action"] == "created"
    exported = scenario_store.export_scenario_package(scenario_id)
    exported_actions = [
        item["chain_defaults"]["world_action"]["card_id"]
        for item in exported["news_store_items"]
    ]
    assert exported_actions == ["war_notice", "scn:legacy:war", "external:legacy_room_card"]
    assert exported["cards"][0]["local_id"] == "war_notice"


def test_template_import_room_snapshot_offer_activation_and_consume(
    world_env: WorldEnv,
) -> None:
    pkg = _remap_package()
    template_id = f"tpl:war-remap-{uuid4().hex[:8]}"
    template_store.import_template_package(
        pkg,
        template_id=template_id,
        actor_id="author",
        publish=True,
    )

    room = f"wt-war-remap-{uuid4().hex[:8]}"
    world_env.create_room(room, epoch=EPOCH)
    prepared = room_store.prepare_room_world_template(
        room,
        template_id=template_id,
        template_version=1,
    )
    assert prepared["action"] == "prepared"
    world_env.initialize_room(room)

    mapped = card_instance_id(room, "war_notice")
    snapshot_items = room_store.get_room_store_items(room)
    assert snapshot_items[0]["chain_defaults"]["world_action"]["card_id"] == mapped
    assert snapshot_items[1]["chain_defaults"]["world_action"]["card_id"] == "scn:legacy:war"
    main_card = world_env.room_main_by_text_prefix(room, "WAR:")
    assert main_card["card_id"] == mapped

    store = SqliteEventStore()
    news = NewsService(store)
    market = NewsMarketService(news, event_store=store)
    reactor_calls = []
    inventory = NewsInventoryService(
        news,
        event_store=store,
        world_hook=build_world_hook(
            news_service=news,
            event_store=store,
            reactor=lambda event: reactor_calls.append(event) or [],
        ),
    )
    make_account(room, "user:alice", cash=10_000.0, news_user=True)

    with in_room(room):
        from ifrontier.app import api as api_module

        source, items, scenario_id = api_module._resolve_active_news_store_items()
        assert source == "snapshot"
        catalog = market.list_catalog(
            "user:alice",
            source=source,
            config_items=items,
            scenario_id=scenario_id,
            now=EPOCH + timedelta(seconds=5),
        )
    offers = {item["description"]: item for item in catalog["items"]}
    offer = offers["remap local war authorization"]
    with in_room(room):
        raw = market_db_offer(offer["offer_id"])
        assert raw is not None
        import json

        content = json.loads(raw["content_json"])
        assert content["chain_defaults"]["world_action"]["card_id"] == mapped
        bought = market.purchase(
            actor="user:alice",
            offer_id=offer["offer_id"],
            request_key=f"buy-remap-{uuid4().hex[:8]}",
            now=EPOCH + timedelta(seconds=6),
        )
    assert bought["instance_id"]
    with in_room(room):
        consumed = inventory.consume_intervention(
            "user:alice",
            bought["instance_id"],
            action="WORLD_WAR_LAUNCH",
            now=EPOCH + timedelta(seconds=10),
        )
    effect = consumed["world_effect"]
    assert effect["status"] == "EXECUTED" and effect["simulated"] is False
    assert effect["occurred_fact_key"] == "world:war:1:began"
    assert effect["scenario_card_id"] == mapped
    assert effect["candidate_id"] == "plot:war:1"
    # Single-owner rule: even when a caller supplies a reactor for the hook,
    # a world action linked to an authored scenario card suppresses it on the
    # direct fact report; the scenario card/exposure owns the reaction.
    assert reactor_calls == []
    pub_variant = query(
        room,
        "SELECT news_variant_id FROM world_fact_publications WHERE fact_key = 'world:war:1:began'",
    )[0]["news_variant_id"]
    assert query(
        room,
        "SELECT COUNT(*) AS n FROM events WHERE event_type IN "
        "('news.broadcasted','EventType.NEWS_BROADCASTED') "
        "AND json_extract(payload_json, '$.variant_id') = ?",
        (pub_variant,),
    )[0]["n"] == 1
    assert query(
        room, "SELECT COUNT(*) AS n FROM events WHERE event_type = 'world.fact.reacted'"
    )[0]["n"] == 0


def market_db_offer(offer_id: str):
    """Read one offer row from the currently scoped room DB."""

    from ifrontier.infra.sqlite import news_market as market_db

    return market_db.get_offer(offer_id)
