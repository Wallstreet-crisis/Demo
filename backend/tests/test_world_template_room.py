"""P1.1 runtime tests: prewritten variants, relative time bases, room frozen
snapshots, hot-edit isolation, explicit reload and legacy-room adoption.

All rooms use the isolated temp room root/global studio database from
``world_env``; no default save is opened.
"""
from __future__ import annotations

import asyncio
import copy
import json
from datetime import datetime, timedelta, timezone

import pytest

from world_template_support import (
    DAY,
    DAY2,
    EPOCH,
    WorldEnv,
    exit_company,
    iso,
    pending_ids,
    register_company,
    sample_package,
    world_env,
)

from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite.db import room_id_var
from ifrontier.services import world_template as store
from ifrontier.services import world_template_room as room_store


def _fail_alt_card(pkg: dict) -> dict:
    return next(c for c in pkg["cards"] if c["local_id"] == "harbor_good")


def _root_card(pkg: dict) -> dict:
    return next(c for c in pkg["cards"] if c["local_id"] == "harbor_root")


def _time_package() -> dict:
    return {
        "format": "ifrontier.world_package",
        "format_version": 2,
        "background_story": "时间基准样局",
        "worldview": {"featured_symbols": ["AAA"]},
        "news_store_items": [],
        "cards": [
            {
                "local_id": "rel_seconds",
                "kind": "RUMOR",
                "text": "REL30",
                "symbols": ["AAA"],
                "schedule": {"mode": "relative", "offset_seconds": 30},
            },
            {
                "local_id": "rel_minutes",
                "kind": "RUMOR",
                "text": "REL120",
                "symbols": ["AAA"],
                "schedule": {"mode": "relative", "minutes": 2},
            },
            {
                "local_id": "rel_days",
                "kind": "RUMOR",
                "text": "REL86400",
                "symbols": ["AAA"],
                "schedule": {"mode": "relative", "days": 1},
            },
            {
                "local_id": "abs_card",
                "kind": "RUMOR",
                "text": "ABS",
                "symbols": ["AAA"],
                "schedule": {"mode": "absolute", "at": "2026-12-20T12:00:00+00:00"},
            },
            {
                "local_id": "legacy_abs",
                "kind": "RUMOR",
                "text": "LEGACY_ABS",
                "symbols": ["AAA"],
                "scheduled_at": "2026-12-21T09:00:00+00:00",
            },
        ],
    }


# ---------------------------------------------------------------------------
# 4. Prewritten variants are candidates, not performed runtime versions
# ---------------------------------------------------------------------------


def test_prewritten_variants_do_not_block_pending_or_trigger_or_count_as_performed(
    world_env: WorldEnv,
) -> None:
    pkg = sample_package()
    imported = store.import_scenario_package("scn:prewritten", pkg, actor_id="author")
    mapping = imported["mapping"]["cards"]
    room = world_env.create_room(scenario_id="scn:prewritten")
    world_env.initialize_room(room)
    register_company(world_env, room)

    root_id = mapping["harbor_root"]
    good_id = mapping["harbor_good"]
    old_id = mapping["harbor_old"]

    # Snapshot carries candidates; news carries no prewritten variant rows.
    snapshot = room_store.get_room_snapshot(room)
    assert snapshot is not None
    assert len(snapshot["cards"]) == 3
    candidates = room_store.list_room_prewritten_variants(room)
    assert {c["phase"] for c in candidates} == {"prewritten"}
    assert {c["source"] for c in candidates} == {"template"}
    assert len(candidates) == 4  # 2 root + 1 good + 1 old
    assert all(c["variant_id"] == c["local_id"] for c in candidates)
    room_variant_rows = world_env.room_news(room)
    assert [r for r in room_variant_rows if r["variant_id"] is not None] == []

    # The old bug: any row with variant_id != NULL made has_variant() true and
    # list_pending_scenario_cards excluded the card.
    token = room_id_var.set(room)
    try:
        assert news_db.has_variant(root_id) is False
        assert news_db.list_pending_scenario_cards(limit=50)
        assert root_id in pending_ids(world_env, room)
        assert good_id in pending_ids(world_env, room)
        assert old_id in pending_ids(world_env, room)
    finally:
        room_id_var.reset(token)

    lifecycle = room_store.get_room_card_lifecycle(room)
    root_state = next(c for c in lifecycle["cards"] if c["card_id"] == root_id)
    assert root_state["stage"] == "draft"
    assert root_state["stages"] == {
        "draft": True,
        "generated": False,
        "delivered": False,
        "broadcast": False,
        "settled": False,
    }
    assert root_state["counts"] == {"prewritten_variants": 2, "runtime_variants": 0}
    assert lifecycle["summary"]["generated"] == 0

    # Node still triggers exactly once by due time and produces a runtime version.
    world_env.tick(room, EPOCH + timedelta(seconds=30))
    root_variants = world_env.room_variants_for_text(room, "ROOT:")
    assert len(root_variants) == 1
    assert root_variants[0]["text"].startswith("ROOT:")
    token = room_id_var.set(room)
    try:
        assert news_db.has_variant(root_id) is True
    finally:
        room_id_var.reset(token)
    assert root_id not in pending_ids(world_env, room)
    # Prewritten candidates remain candidates and do not become runtime rows.
    candidates_after = room_store.list_room_prewritten_variants(room, card_id=root_id)
    assert len(candidates_after) == 2
    assert all(c["phase"] == "prewritten" for c in candidates_after)
    assert all("PREWRITTEN:" not in (r["text"] or "") for r in world_env.room_news(room))

    # A second tick must not emit the root node again.
    world_env.tick(room, EPOCH + timedelta(seconds=35))
    assert len(world_env.room_variants_for_text(room, "ROOT:")) == 1

    lifecycle_after = room_store.get_room_card_lifecycle(room)
    root_after = next(c for c in lifecycle_after["cards"] if c["card_id"] == root_id)
    assert root_after["stages"]["generated"] is True
    # MAJOR_EVENT root broadcasts on success; broadcast delivery + event are
    # explicit artifacts, not inferred from variant count.
    assert root_after["stages"]["broadcast"] is True
    assert root_after["stages"]["delivered"] is True
    assert root_after["stages"]["settled"] is True
    assert root_after["counts"] == {"prewritten_variants": 2, "runtime_variants": 1}
    assert root_after["outcome"] == "SUCCESS"
    assert root_after["stage"] == "settled"
    # Child nodes were not performed by the root trigger alone.
    good_before = next(c for c in lifecycle_after["cards"] if c["card_id"] == good_id)
    assert good_before["stages"]["generated"] is False
    assert good_before["counts"] == {"prewritten_variants": 1, "runtime_variants": 0}

    world_env.tick(room, EPOCH + timedelta(seconds=60))
    world_env.tick(room, EPOCH + timedelta(seconds=90))
    assert len(world_env.room_variants_for_text(room, "GOOD:")) == 1
    assert len(world_env.room_variants_for_text(room, "OLD:")) == 1
    assert world_env.room_variants_for_text(room, "ALT:") == []
    final = room_store.get_room_card_lifecycle(room)
    assert final["summary"]["generated"] == 3
    assert len(final["prewritten_variants"]) == 4
    for card in final["cards"]:
        assert len(card["prewritten_variants"]) >= 1


# ---------------------------------------------------------------------------
# 5. Relative time / fixed calendar time / opening time base
# ---------------------------------------------------------------------------


def test_relative_time_resolves_once_per_room_opening_and_survives_restart(
    world_env: WorldEnv,
) -> None:
    pkg = _time_package()
    imported = store.import_scenario_package("scn:time", pkg, actor_id="author")
    mapping = imported["mapping"]["cards"]
    room_a = world_env.create_room(scenario_id="scn:time", epoch=EPOCH)
    room_b = world_env.create_room(scenario_id="scn:time", epoch=DAY2)
    world_env.initialize_room(room_a)
    world_env.initialize_room(room_b)

    def scheduled(room: str) -> dict:
        rows = {r["card_id"]: r for r in world_env.room_news(room, main_only=True)}
        return {local: rows[card_id]["scheduled_at"] for local, card_id in mapping.items()}

    a = scheduled(room_a)
    b = scheduled(room_b)
    assert a["rel_seconds"] == iso(EPOCH + timedelta(seconds=30))
    assert a["rel_minutes"] == iso(EPOCH + timedelta(seconds=120))
    assert a["rel_days"] == iso(EPOCH + timedelta(days=1))
    assert a["abs_card"] == "2026-12-20T12:00:00+00:00"
    assert a["legacy_abs"] == "2026-12-21T09:00:00+00:00"

    assert b["rel_seconds"] == iso(DAY2 + timedelta(seconds=30))
    assert b["rel_minutes"] == iso(DAY2 + timedelta(seconds=120))
    assert b["rel_days"] == iso(DAY2 + timedelta(days=1))
    # Calendar-fixed cards keep their authored instant on any opening day.
    assert b["abs_card"] == "2026-12-20T12:00:00+00:00"
    assert b["legacy_abs"] == "2026-12-21T09:00:00+00:00"

    snap_a = room_store.get_room_snapshot(room_a)
    snap_b = room_store.get_room_snapshot(room_b)
    assert snap_a["time_base"]["logical_start_utc"] == iso(EPOCH)
    assert snap_b["time_base"]["logical_start_utc"] == iso(DAY2)
    assert snap_a["time_base"]["source"] == "room_clock_at_snapshot"

    # Different-day opening does not accumulate a backlog: at B's opening
    # instant nothing relative is due yet.
    world_env.tick(room_b, DAY2 + timedelta(seconds=29))
    assert world_env.room_news(room_b, main_only=True)
    assert [r for r in world_env.room_news(room_b) if r["variant_id"] is not None] == []
    assert len(pending_ids(world_env, room_b)) == 5
    world_env.tick(room_b, DAY2 + timedelta(seconds=30))
    assert len(world_env.room_variants_for_text(room_b, "REL30")) == 1
    assert world_env.room_variants_for_text(room_b, "REL120") == []

    # Restart after the wall/real clock moved to another day must not re-resolve
    # relative offsets or rebase the opening time base.
    world_env.monkeypatch.setenv("IF_GAME_NOW_UTC", iso(DAY2 + timedelta(hours=5)))
    world_env.restart_room(room_a)
    a_after = scheduled(room_a)
    assert a_after == a
    snap_a_after = room_store.get_room_snapshot(room_a)
    assert snap_a_after["time_base"]["logical_start_utc"] == iso(EPOCH)
    # No card was duplicated by the restart.
    assert len(world_env.room_news(room_a, main_only=True)) == 5


# ---------------------------------------------------------------------------
# 3. Frozen snapshot: hot edit, restart, store, deletion, legacy adoption
# ---------------------------------------------------------------------------


def test_hot_edit_affects_new_rooms_only_and_restart_keeps_frozen_version(
    world_env: WorldEnv,
) -> None:
    pkg1 = sample_package()
    store.import_scenario_package("scn:frozen", pkg1, actor_id="author")
    room_a = world_env.create_room(scenario_id="scn:frozen", epoch=EPOCH)
    world_env.initialize_room(room_a)
    snap_before = room_store.get_room_snapshot(room_a)
    assert snap_before is not None
    assert snap_before["background_story"] == pkg1["background_story"]
    assert room_store.get_room_store_items(room_a)[0]["price_cash"] == 500.0

    # Author hot-edits the scenario (same scenario id, new package hash).
    pkg2 = copy.deepcopy(pkg1)
    pkg2["background_story"] = "海港样局 A - 第二版"
    _root_card(pkg2)["text"] = "ROOT V2: 罢工已经提前开始。"
    _root_card(pkg2)["schedule"] = {"mode": "relative", "offset_seconds": 300}
    _root_card(pkg2)["scheduled_at"] = "2026-01-01T00:05:00+00:00"
    _fail_alt_card(pkg2)["text"] = "GOOD V2: 第二版利好。"
    for item in pkg2["news_store_items"]:
        if item["kind"] == "RUMOR":
            item["price_cash"] = 777.0
    pkg2["cards"].append(
        {
            "local_id": "harbor_new",
            "kind": "RUMOR",
            "text": "NEW V2: 新增节点。",
            "symbols": ["AAA"],
            "schedule": {"mode": "relative", "offset_seconds": 120},
            "scheduled_at": "2026-01-01T00:02:00+00:00",
        }
    )
    replaced = store.import_scenario_package("scn:frozen", pkg2, actor_id="author")
    assert replaced["action"] == "replaced"

    # A room opened after the edit gets the new version.
    room_c = world_env.create_room(scenario_id="scn:frozen", epoch=EPOCH)
    world_env.initialize_room(room_c)
    c_news = {r["text"]: r for r in world_env.room_news(room_c, main_only=True)}
    assert any(t.startswith("ROOT V2:") for t in c_news)
    assert "ROOT V2: 罢工已经提前开始。" in c_news
    assert len(c_news) == 4
    assert room_store.get_room_store_items(room_c)[0]["price_cash"] == 777.0
    assert room_store.get_room_snapshot(room_c)["background_story"] == "海港样局 A - 第二版"

    # Restarting room A keeps its frozen v1 snapshot: old text, old time, old
    # store, old card count, and the same package hash.
    world_env.restart_room(room_a)
    a_news = {r["text"]: r for r in world_env.room_news(room_a, main_only=True)}
    assert "ROOT V2: 罢工已经提前开始。" not in a_news
    assert "ROOT: 港口罢工预告，码头工会威胁下周停工。" in a_news
    assert len(a_news) == 3
    snap_after = room_store.get_room_snapshot(room_a)
    assert snap_after["package_hash"] == snap_before["package_hash"]
    assert snap_after["template_version"] == snap_before["template_version"]
    assert snap_after["background_story"] == pkg1["background_story"]
    assert room_store.get_room_store_items(room_a)[0]["price_cash"] == 500.0
    old_row = world_env.room_main_by_text_prefix(room_a, "ROOT:")
    assert old_row["scheduled_at"] == iso(EPOCH + timedelta(seconds=30))

    # Deleting the authoring scenario must not affect the running snapshot.
    store.delete_scenario("scn:frozen")
    world_env.restart_room(room_a)
    assert "ROOT: 港口罢工预告，码头工会威胁下周停工。" in {
        r["text"] for r in world_env.room_news(room_a, main_only=True)
    }
    assert room_store.get_room_snapshot(room_a)["package_hash"] == snap_before["package_hash"]


def test_explicit_reload_updates_unperformed_and_preserves_performed(world_env: WorldEnv) -> None:
    pkg1 = sample_package()
    store.import_scenario_package("scn:reload", pkg1, actor_id="author")
    room = world_env.create_room(scenario_id="scn:reload", epoch=EPOCH)
    world_env.initialize_room(room)
    register_company(world_env, room)
    world_env.tick(room, EPOCH + timedelta(seconds=30))
    root_row = world_env.room_main_by_text_prefix(room, "ROOT:")
    root_id = root_row["card_id"]
    assert world_env.room_variants_for_text(room, "ROOT:")
    assert root_row["scenario_outcome"] == "SUCCESS"

    pkg2 = copy.deepcopy(pkg1)
    _root_card(pkg2)["text"] = "ROOT RELOADED: 不应覆盖已演出的根卡。"
    _fail_alt_card(pkg2)["text"] = "GOOD RELOADED: 未演出分支更新。"
    _fail_alt_card(pkg2)["variants"][0]["text"] = "PREWRITTEN RELOADED: 更新后的候选稿。"
    _fail_alt_card(pkg2)["schedule"] = {"mode": "relative", "offset_seconds": 70}
    _fail_alt_card(pkg2)["scheduled_at"] = "2026-01-01T00:01:10+00:00"
    pkg2["cards"] = [c for c in pkg2["cards"] if c["local_id"] != "harbor_old"]
    pkg2["cards"].append(
        {
            "local_id": "harbor_new",
            "kind": "RUMOR",
            "text": "NEW RELOADED: 新增节点。",
            "symbols": ["AAA"],
            "schedule": {"mode": "relative", "offset_seconds": 120},
            "scheduled_at": "2026-01-01T00:02:00+00:00",
        }
    )
    store.import_scenario_package("scn:reload", pkg2, actor_id="author")

    # A plain restart does NOT pick up the edit...
    world_env.restart_room(room)
    assert world_env.room_variants_for_text(room, "ROOT:")
    assert not any(
        str(r["text"]).startswith("ROOT RELOADED:")
        for r in world_env.room_news(room, main_only=True)
    )

    # ...only an explicit reload does.
    result = room_store.reload_room_world_template(room, scenario_id="scn:reload")
    assert result["action"] == "reloaded"
    assert result["previous"]["package_hash"] != result["snapshot"]["package_hash"]
    assert result["counts"]["updated"] >= 1
    assert result["counts"]["preserved_performed"] >= 1
    assert result["counts"]["removed"] == 1  # harbor_old was unperformed
    main = {r["card_id"]: r for r in world_env.room_news(room, main_only=True)}

    # Performed root: row text, scheduled_at, outcome, and runtime variant kept.
    assert main[root_id]["text"].startswith("ROOT:")
    assert main[root_id]["scheduled_at"] == iso(EPOCH + timedelta(seconds=30))
    assert main[root_id]["scenario_outcome"] == "SUCCESS"
    assert len(world_env.room_variants_for_text(room, "ROOT:")) == 1

    # Unperformed good branch: refreshed text/schedule, candidates replaced.
    good_row = next(
        r for r in main.values() if (r["text"] or "").startswith("GOOD RELOADED:")
    )
    assert good_row["scheduled_at"] == iso(EPOCH + timedelta(seconds=70))
    assert good_row["activated_at"] is None
    candidate_texts = {c["text"] for c in room_store.list_room_prewritten_variants(room)}
    assert "PREWRITTEN: 临时协议仍待会员批准。" not in candidate_texts  # old good candidate replaced
    assert "PREWRITTEN RELOADED: 更新后的候选稿。" in candidate_texts
    assert "PREWRITTEN: 旧闻附注：当年的协议并未生效。" not in candidate_texts  # old removed card
    # Removed unperformed old-news branch is gone; new node exists.
    assert not any((r["text"] or "").startswith("OLD:") for r in main.values())
    new_row = next(r for r in main.values() if (r["text"] or "").startswith("NEW RELOADED:"))
    assert new_row["scheduled_at"] == iso(EPOCH + timedelta(seconds=120))

    # Further hot edits do not reach the room without another reload.
    pkg3 = copy.deepcopy(pkg2)
    next(c for c in pkg3["cards"] if c["local_id"] == "harbor_new")["text"] = "NEW V3"
    store.import_scenario_package("scn:reload", pkg3, actor_id="author")
    world_env.restart_room(room)
    assert not any(
        (r["text"] or "").startswith("NEW V3")
        for r in world_env.room_news(room, main_only=True)
    )
    assert room_store.get_room_snapshot(room)["package_hash"] == result["snapshot"]["package_hash"]


def test_legacy_room_adopts_existing_rows_instead_of_rereading_global(world_env: WorldEnv) -> None:
    pkg1 = sample_package()
    store.import_scenario_package("scn:legacy-room", pkg1, actor_id="author")
    room = world_env.create_room(scenario_id="scn:legacy-room", epoch=EPOCH)
    world_env.initialize_room(room)
    old_ids = {r["card_id"]: r["text"] for r in world_env.room_news(room, main_only=True)}
    assert len(old_ids) == 3

    # Simulate a legacy room: no snapshot/candidates, only news rows copied by
    # the old initialize_db path -- including the old bug where prewritten
    # variants were copied into the room's ``news`` table.
    token = room_id_var.set(room)
    try:
        from ifrontier.infra.sqlite.db import get_connection

        conn = get_connection()
        root_row = world_env.room_main_by_text_prefix(room, "ROOT:")
        now = iso(EPOCH)
        with conn:
            conn.execute("DELETE FROM room_world_template_snapshot")
            conn.execute("DELETE FROM world_card_variants")
            conn.execute(
                "INSERT INTO news (card_id, variant_id, kind, text, symbols_json, tags_json, "
                "truth_payload_json, created_at, author_id, rarity, scenario_id) "
                "VALUES (?, ?, 'RUMOR', ?, '[]', '[]', '{}', ?, 'author', 'COMMON', ?)",
                (
                    root_row["card_id"],
                    "legacy_prewritten_1",
                    "PREWRITTEN LEGACY: 旧导入写入 news 的预写稿。",
                    now,
                    "scn:legacy-room",
                ),
            )
    finally:
        room_id_var.reset(token)
    assert room_store.get_room_snapshot(room) is None

    # Global template hot-edited while the legacy room was offline.
    pkg2 = copy.deepcopy(pkg1)
    _root_card(pkg2)["text"] = "ROOT V2 GLOBAL: 热改后的根卡。"
    store.import_scenario_package("scn:legacy-room", pkg2, actor_id="author")

    world_env.restart_room(room)
    adopted = room_store.get_room_snapshot(room)
    assert adopted is not None
    assert adopted["time_base"]["source"] == "adopted_existing_room"
    current = {r["card_id"]: r["text"] for r in world_env.room_news(room, main_only=True)}
    assert current == old_ids
    assert all(text != "ROOT V2 GLOBAL: 热改后的根卡。" for text in current.values())
    # Pending/runtime state remained intact (no duplicates).
    assert len(current) == 3
    # The legacy prewritten variant was moved out of news into candidates, so
    # it neither blocks the node nor counts as a performance.
    legacy_candidates = room_store.list_room_prewritten_variants(room)
    assert len(legacy_candidates) == 1
    assert legacy_candidates[0]["variant_id"] == "legacy_prewritten_1"
    assert legacy_candidates[0]["phase"] == "prewritten"
    assert legacy_candidates[0]["text"].startswith("PREWRITTEN LEGACY:")
    assert [r for r in world_env.room_news(room) if r["variant_id"] is not None] == []
    root_id = root_row["card_id"]
    assert root_id in pending_ids(world_env, room)
    token = room_id_var.set(room)
    try:
        assert news_db.has_variant(root_id) is False
    finally:
        room_id_var.reset(token)

    # A second restart now uses the adopted snapshot and stays on the same version.
    world_env.restart_room(room)
    assert {r["card_id"]: r["text"] for r in world_env.room_news(room, main_only=True)} == old_ids
    assert room_store.get_room_snapshot(room)["package_hash"] == adopted["package_hash"]
    assert len(room_store.list_room_prewritten_variants(room)) == 1
    assert [r for r in world_env.room_news(room) if r["variant_id"] is not None] == []


# ---------------------------------------------------------------------------
# RoomManager real start/stop/restart + snapshot
# ---------------------------------------------------------------------------


def test_room_manager_start_stop_restart_keeps_snapshot_and_state(world_env: WorldEnv) -> None:
    pkg = sample_package()
    store.import_scenario_package("scn:manager", pkg, actor_id="author")
    room = world_env.create_room(scenario_id="scn:manager", epoch=EPOCH)

    async def _run() -> None:
        engine = await world_env.start_room(room)
        world_env.silence_engine(engine)
        try:
            assert engine is not None
            snap1 = room_store.get_room_snapshot(room)
            rows1 = world_env.room_news(room, main_only=True)
            assert len(rows1) == 3
            await world_env.tick_engine(room, engine, EPOCH + timedelta(seconds=30), limit=50)
            assert len(world_env.room_variants_for_text(room, "ROOT:")) == 1
            await world_env.stop_room(room)
            # A stopped room still has its snapshot/state on disk.
            assert room_store.get_room_snapshot(room)["package_hash"] == snap1["package_hash"]
            engine2 = await world_env.start_room(room)
            world_env.silence_engine(engine2)
            snap2 = room_store.get_room_snapshot(room)
            rows2 = world_env.room_news(room, main_only=True)
            assert snap2["package_hash"] == snap1["package_hash"]
            assert [r["card_id"] for r in rows2] == [r["card_id"] for r in rows1]
            assert len(world_env.room_variants_for_text(room, "ROOT:")) == 1
            # The performed root is not triggered again after restart.
            await world_env.tick_engine(room, engine2, EPOCH + timedelta(seconds=40), limit=50)
            assert len(world_env.room_variants_for_text(room, "ROOT:")) == 1
        finally:
            await world_env.stop_room(room)

    asyncio.run(_run())


def test_room_store_and_narrative_meta_come_from_snapshot(world_env: WorldEnv) -> None:
    pkg = sample_package()
    store.import_scenario_package("scn:store-meta", pkg, actor_id="author")
    room = world_env.create_room(scenario_id="scn:store-meta", epoch=EPOCH)
    world_env.initialize_room(room)
    narrative = room_store.get_room_narrative_meta(room)
    assert narrative is not None
    assert narrative["source_scenario_id"] == "scn:store-meta"
    assert narrative["background_story"] == pkg["background_story"]
    assert narrative["time_base"]["logical_start_utc"] == iso(EPOCH)
    items = room_store.get_room_store_items(room)
    assert [item["kind"] for item in items] == ["RUMOR", "MAJOR_EVENT"]
    chain = next(i for i in items if i["kind"] == "MAJOR_EVENT")["chain_tree"]
    assert len(chain) == 2
    assert chain[1]["parent_node_id"] == chain[0]["node_id"]
    # unbound legacy room without any snapshot has no frozen store config
    bare = world_env.create_room(room_id="wt-bare-room")
    assert room_store.get_room_store_items(bare) is None
    assert room_store.get_room_snapshot(bare) is None


def test_room_pins_published_template_version_and_template_hot_edit_only_affects_new_rooms(
    world_env: WorldEnv,
) -> None:
    from ifrontier.services import world_template_templates as tpl
    from ifrontier.services.world_template_package import (
        normalize_world_package,
        package_content_hash,
    )

    pkg1 = sample_package()
    tpl.import_template_package(pkg1, template_id="tpl:room", actor_id="author", publish=True)
    exp_v1 = tpl.export_template_package("tpl:room", version=1)
    hash_v1 = package_content_hash(normalize_world_package(exp_v1))

    # Prepare before the room engine has created the news schema: only the
    # snapshot is persisted; initialize_db applies it on first boot.
    room1 = world_env.create_room(room_id="wt-template-room-1", epoch=EPOCH)
    prepared = room_store.prepare_room_world_template(
        room1, template_id="tpl:room", template_version=1
    )
    assert prepared["action"] == "prepared"
    assert prepared["source"] == "template"
    assert prepared["counts"]["applied"] is False
    assert room_store.get_room_snapshot(room1)["template_version"] == 1
    world_env.initialize_room(room1)
    snap1 = room_store.get_room_snapshot(room1)
    assert snap1["template_id"] == "tpl:room"
    assert snap1["template_version"] == 1
    assert snap1["package_hash"] == hash_v1
    assert snap1["time_base"]["logical_start_utc"] == iso(EPOCH)
    root1 = world_env.room_main_by_text_prefix(room1, "ROOT:")
    assert root1["scheduled_at"] == iso(EPOCH + timedelta(seconds=30))
    assert len(world_env.room_news(room1, main_only=True)) == 3
    assert room_store.get_room_store_items(room1)[0]["price_cash"] == 500.0

    # Hot edit the template: draft -> publish version 2.
    pkg2 = copy.deepcopy(pkg1)
    _root_card(pkg2)["text"] = "ROOT TPL V2: 第二版模板。"
    _root_card(pkg2)["schedule"] = {"mode": "relative", "offset_seconds": 300}
    _root_card(pkg2)["scheduled_at"] = "2026-01-01T00:05:00+00:00"
    for item in pkg2["news_store_items"]:
        if item["kind"] == "RUMOR":
            item["price_cash"] = 777.0
    tpl.save_template_draft("tpl:room", pkg2, actor_id="author")
    pub = tpl.publish_template_version("tpl:room", actor_id="author", note="v2")
    assert pub["version"] == 2
    exp_v2 = tpl.export_template_package("tpl:room", version=2)
    hash_v2 = package_content_hash(normalize_world_package(exp_v2))
    assert hash_v2 != hash_v1

    # Existing room keeps v1 across restart; no global re-read.
    world_env.restart_room(room1)
    snap1_after = room_store.get_room_snapshot(room1)
    assert snap1_after["package_hash"] == hash_v1
    assert snap1_after["template_version"] == 1
    assert snap1_after["time_base"]["logical_start_utc"] == iso(EPOCH)
    assert len(world_env.room_news(room1, main_only=True)) == 3
    assert world_env.room_main_by_text_prefix(room1, "ROOT:")["text"].startswith("ROOT:")
    assert room_store.get_room_store_items(room1)[0]["price_cash"] == 500.0

    # New room prepared from the template's latest published version gets v2.
    room2 = world_env.create_room(room_id="wt-template-room-2", epoch=EPOCH)
    room_store.prepare_room_world_template(room2, template_id="tpl:room")
    world_env.initialize_room(room2)
    snap2 = room_store.get_room_snapshot(room2)
    assert snap2["template_version"] == 2
    assert snap2["package_hash"] == hash_v2
    assert snap2["time_base"]["logical_start_utc"] == iso(EPOCH)
    assert world_env.room_main_by_text_prefix(room2, "ROOT TPL V2:")["scheduled_at"] == iso(
        EPOCH + timedelta(seconds=300)
    )
    assert len(world_env.room_news(room2, main_only=True)) == 3
    assert room_store.get_room_store_items(room2)[0]["price_cash"] == 777.0
    # Template-scoped rooms allocate room-local ids, so two rooms never share ids.
    assert {r["card_id"] for r in world_env.room_news(room1, main_only=True)}.isdisjoint(
        {r["card_id"] for r in world_env.room_news(room2, main_only=True)}
    )
