"""Sample A (design/20 §6 P0 acceptance): one template imported twice, two rooms
opened on different days, prewritten variants, a company-state guarded branch,
stop/restart, and a hot edit of the source template.

The run uses production ``RoomManager.start_room/stop_room`` and the production
``NewsTickEngine.tick`` with an explicit logical instant; only random
small-news/chain spawns and bot model reactions are silenced.  A compact JSON
summary is printed (run with ``-s``) and stored under the test's tmp directory.
"""
from __future__ import annotations

import asyncio
import copy
import json
from datetime import timedelta

from world_template_support import (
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

from ifrontier.services import world_template as store
from ifrontier.services import world_template_room as room_store
from ifrontier.services.world_template_common import semantic_package_view


def _card(pkg: dict, local_id: str) -> dict:
    return next(c for c in pkg["cards"] if c["local_id"] == local_id)


def test_sample_a_two_imports_two_rooms_branch_restart_hot_edit(world_env: WorldEnv) -> None:
    pkg_v1 = sample_package()

    # 1) Same template imported twice into two new scenarios.
    imp_a = store.import_scenario_package("scn:sample-a", pkg_v1, actor_id="author")
    imp_b = store.import_scenario_package("scn:sample-b", pkg_v1, actor_id="author")
    assert imp_a["action"] == imp_b["action"] == "created"
    assert imp_a["mapping"]["cards"]["harbor_root"] != imp_b["mapping"]["cards"]["harbor_root"]
    exp_a = store.export_scenario_package("scn:sample-a")
    exp_b = store.export_scenario_package("scn:sample-b")
    assert semantic_package_view(exp_a) == semantic_package_view(exp_b)

    # 2) Two rooms: A opens on day 1, B opens on a different day (day 3).
    room_a = world_env.create_room(scenario_id="scn:sample-a", epoch=EPOCH)
    room_b = world_env.create_room(scenario_id="scn:sample-b", epoch=DAY2)
    room_c: str | None = None

    summary: dict = {}

    async def _run() -> None:
        nonlocal room_c
        eng_a = await world_env.start_room(room_a)
        eng_b = await world_env.start_room(room_b)
        world_env.silence_engine(eng_a)
        world_env.silence_engine(eng_b)
        try:
            snap_a = room_store.get_room_snapshot(room_a)
            snap_b = room_store.get_room_snapshot(room_b)
            assert snap_a["time_base"]["logical_start_utc"] == iso(EPOCH)
            assert snap_b["time_base"]["logical_start_utc"] == iso(DAY2)
            assert snap_a["package_hash"] == snap_b["package_hash"]
            # The room pins exactly the imported package hash.
            assert snap_a["package_hash"] == imp_a["package_hash"]
            assert snap_b["package_hash"] == imp_b["package_hash"]
            assert snap_a["cards"][0]["scheduled_at"] == iso(EPOCH + timedelta(seconds=30))
            assert snap_b["cards"][0]["scheduled_at"] == iso(DAY2 + timedelta(seconds=30))

            # 3) Company state differs per room: A operating, B exited.
            register_company(world_env, room_a)
            register_company(world_env, room_b)
            # BBB stays operating in both rooms: the harbor-wide root card is
            # a macro warning, not a single-issuer operating report.
            register_company(world_env, room_a, symbol="BBB")
            register_company(world_env, room_b, symbol="BBB")
            exit_company(world_env, room_b, at=DAY2)

            # Prewritten variants exist as candidates in both rooms and do not
            # make the scheduled nodes "already performed".
            assert len(room_store.list_room_prewritten_variants(room_a)) == 4
            assert len(room_store.list_room_prewritten_variants(room_b)) == 4
            assert len(pending_ids(world_env, room_a)) == 3
            assert len(pending_ids(world_env, room_b)) == 3
            assert [r for r in world_env.room_news(room_a) if r["variant_id"] is not None] == []
            assert [r for r in world_env.room_news(room_b) if r["variant_id"] is not None] == []

            # 4) Different-day opening does not backlog: B at start+29 has nothing.
            await world_env.tick_engine(room_b, eng_b, DAY2 + timedelta(seconds=29), limit=50)
            assert [r for r in world_env.room_news(room_b) if r["variant_id"] is not None] == []

            # Root due at start+30 in each room (relative offsets resolved once).
            await world_env.tick_engine(room_a, eng_a, EPOCH + timedelta(seconds=30), limit=50)
            await world_env.tick_engine(room_b, eng_b, DAY2 + timedelta(seconds=30), limit=50)
            assert len(world_env.room_variants_for_text(room_a, "ROOT:")) == 1
            assert len(world_env.room_variants_for_text(room_b, "ROOT:")) == 1
            root_a = world_env.room_main_by_text_prefix(room_a, "ROOT:")
            root_b = world_env.room_main_by_text_prefix(room_b, "ROOT:")
            assert root_a["scheduled_at"] == iso(EPOCH + timedelta(seconds=30))
            assert root_b["scheduled_at"] == iso(DAY2 + timedelta(seconds=30))

            # Branch due at start+60: A emits GOOD; B (company EXITED) emits ALT
            # and never emits the bullish version.
            await world_env.tick_engine(room_a, eng_a, EPOCH + timedelta(seconds=60), limit=50)
            await world_env.tick_engine(room_b, eng_b, DAY2 + timedelta(seconds=60), limit=50)
            assert len(world_env.room_variants_for_text(room_a, "GOOD:")) == 1
            assert world_env.room_variants_for_text(room_a, "ALT:") == []
            assert world_env.room_variants_for_text(room_b, "GOOD:") == []
            assert len(world_env.room_variants_for_text(room_b, "ALT:")) == 1

            # Old-news branch has no company-state guard and is allowed in both.
            await world_env.tick_engine(room_a, eng_a, EPOCH + timedelta(seconds=90), limit=50)
            await world_env.tick_engine(room_b, eng_b, DAY2 + timedelta(seconds=90), limit=50)
            assert len(world_env.room_variants_for_text(room_a, "OLD:")) == 1
            assert len(world_env.room_variants_for_text(room_b, "OLD:")) == 1

            lifecycle_a = room_store.get_room_card_lifecycle(room_a)
            lifecycle_b = room_store.get_room_card_lifecycle(room_b)
            by_id_a = {c["card_id"]: c for c in lifecycle_a["cards"]}
            by_id_b = {c["card_id"]: c for c in lifecycle_b["cards"]}
            good_a = by_id_a[imp_a["mapping"]["cards"]["harbor_good"]]
            good_b = by_id_b[imp_b["mapping"]["cards"]["harbor_good"]]
            assert good_a["outcome"] == "SUCCESS"
            assert good_a["stages"]["generated"] is True
            assert good_b["outcome"] == "FAILURE"
            assert good_b["stages"]["generated"] is True
            assert any(v["text"].startswith("ALT:") for v in good_b["runtime_variants"])
            assert all(v["text"].startswith("ALT:") for v in good_b["runtime_variants"])
            for lc in (lifecycle_a, lifecycle_b):
                assert len(lc["prewritten_variants"]) == 4
                assert all(v["phase"] == "prewritten" for v in lc["prewritten_variants"])
            assert len(world_env.room_news(room_a)) == 3 + 3  # 3 main + 3 runtime versions
            assert len(world_env.room_news(room_b)) == 3 + 3
            assert all(
                "PREWRITTEN:" not in str(r["text"] or "")
                for r in world_env.room_news(room_a) + world_env.room_news(room_b)
            )

            # Store config and events did not cross rooms: A has no ALT event,
            # B has no GOOD runtime version (the draft main text remains in the
            # room as the template instance; only runtime versions are delivered).
            assert all(
                "ALT:" not in str(r["text"] or "")
                for r in world_env.room_news(room_a)
                if r["variant_id"] is not None
            )
            assert all(
                "GOOD:" not in str(r["text"] or "")
                for r in world_env.room_news(room_b)
                if r["variant_id"] is not None
            )
            emitted_events_b = world_env.query(
                room_b,
                "SELECT payload_json FROM events WHERE event_type IN ('news.variant_emitted', 'EventType.NEWS_VARIANT_EMITTED')",
            )
            assert emitted_events_b
            assert all("GOOD:" not in str(e["payload_json"] or "") for e in emitted_events_b)

            # 5) Stop both rooms; hot-edit the source template of A only.
            await world_env.stop_room(room_a)
            await world_env.stop_room(room_b)

            pkg_v2 = copy.deepcopy(pkg_v1)
            pkg_v2["background_story"] = "海港样局 A - 热改第二版"
            _card(pkg_v2, "harbor_root")["text"] = "ROOT V2: 热改后的罢工预告。"
            _card(pkg_v2, "harbor_root")["schedule"] = {"mode": "relative", "offset_seconds": 300}
            _card(pkg_v2, "harbor_root")["scheduled_at"] = "2026-01-01T00:05:00+00:00"
            _card(pkg_v2, "harbor_good")["text"] = "GOOD V2: 热改后的利好。"
            for item in pkg_v2["news_store_items"]:
                if item["kind"] == "RUMOR":
                    item["price_cash"] = 777.0
            pkg_v2["cards"].append(
                {
                    "local_id": "harbor_new",
                    "kind": "RUMOR",
                    "text": "NEW V2: 热改新增节点。",
                    "symbols": ["AAA"],
                    "schedule": {"mode": "relative", "offset_seconds": 120},
                    "scheduled_at": "2026-01-01T00:02:00+00:00",
                }
            )
            hot = store.import_scenario_package("scn:sample-a", pkg_v2, actor_id="author")
            assert hot["action"] == "replaced"

            # 6) Restart both existing rooms: A and B keep their frozen versions.
            eng_a2 = await world_env.start_room(room_a)
            eng_b2 = await world_env.start_room(room_b)
            world_env.silence_engine(eng_a2)
            world_env.silence_engine(eng_b2)
            snap_a2 = room_store.get_room_snapshot(room_a)
            snap_b2 = room_store.get_room_snapshot(room_b)
            assert snap_a2["package_hash"] == snap_a["package_hash"]
            assert snap_b2["package_hash"] == snap_b["package_hash"]
            assert snap_a2["background_story"] == pkg_v1["background_story"]
            assert snap_b2["background_story"] == pkg_v1["background_story"]
            for room in (room_a, room_b):
                texts = [r["text"] for r in world_env.room_news(room, main_only=True)]
                assert not any(t.startswith("ROOT V2:") for t in texts)
                assert not any(t.startswith("NEW V2:") for t in texts)
                assert len(texts) == 3
                assert room_store.get_room_store_items(room)[0]["price_cash"] == 500.0
            assert world_env.room_main_by_text_prefix(room_a, "ROOT:")["scheduled_at"] == iso(EPOCH + timedelta(seconds=30))
            assert len(world_env.room_variants_for_text(room_a, "ROOT:")) == 1
            assert len(world_env.room_variants_for_text(room_b, "ALT:")) == 1

            # 7) A newly opened room from the hot-edited source gets v2 only.
            room_c = world_env.create_room(scenario_id="scn:sample-a", epoch=DAY2)
            eng_c = await world_env.start_room(room_c)
            world_env.silence_engine(eng_c)
            snap_c = room_store.get_room_snapshot(room_c)
            assert snap_c["package_hash"] == hot["package_hash"]
            assert snap_c["package_hash"] != snap_a["package_hash"]
            c_texts = {r["text"] for r in world_env.room_news(room_c, main_only=True)}
            assert "ROOT V2: 热改后的罢工预告。" in c_texts
            assert "NEW V2: 热改新增节点。" in c_texts
            assert "ROOT: 港口罢工预告，码头工会威胁下周停工。" not in c_texts
            assert len(c_texts) == 4
            assert room_store.get_room_store_items(room_c)[0]["price_cash"] == 777.0
            root_c = world_env.room_main_by_text_prefix(room_c, "ROOT V2:")
            assert root_c["scheduled_at"] == iso(DAY2 + timedelta(seconds=300))
            assert len(pending_ids(world_env, room_c)) == 4
            register_company(world_env, room_c)
            await world_env.tick_engine(room_c, eng_c, DAY2 + timedelta(seconds=300), limit=50)
            assert len(world_env.room_variants_for_text(room_c, "ROOT V2:")) == 1
            # Old rooms remain untouched by C's progression.
            assert world_env.room_variants_for_text(room_a, "ROOT V2:") == []
            assert world_env.room_variants_for_text(room_b, "ROOT V2:") == []
            assert len(world_env.room_variants_for_text(room_a, "ROOT:")) == 1

            summary.update(
                {
                    "scenarios": {"a": "scn:sample-a", "b": "scn:sample-b"},
                    "rooms": {
                        "A": {
                            "opening_day": iso(EPOCH),
                            "template_version": snap_a2["template_version"],
                            "package_hash": snap_a2["package_hash"],
                            "root_scheduled_at": world_env.room_main_by_text_prefix(room_a, "ROOT:")["scheduled_at"],
                            "root_runtime_variants": len(world_env.room_variants_for_text(room_a, "ROOT:")),
                            "good_versions": len(world_env.room_variants_for_text(room_a, "GOOD:")),
                            "alt_versions": len(world_env.room_variants_for_text(room_a, "ALT:")),
                            "old_versions": len(world_env.room_variants_for_text(room_a, "OLD:")),
                            "prewritten_candidates": len(room_store.list_room_prewritten_variants(room_a)),
                            "store_rumor_price": room_store.get_room_store_items(room_a)[0]["price_cash"],
                        },
                        "B": {
                            "opening_day": iso(DAY2),
                            "template_version": snap_b2["template_version"],
                            "package_hash": snap_b2["package_hash"],
                            "root_scheduled_at": world_env.room_main_by_text_prefix(room_b, "ROOT:")["scheduled_at"],
                            "root_runtime_variants": len(world_env.room_variants_for_text(room_b, "ROOT:")),
                            "good_versions": len(world_env.room_variants_for_text(room_b, "GOOD:")),
                            "alt_versions": len(world_env.room_variants_for_text(room_b, "ALT:")),
                            "old_versions": len(world_env.room_variants_for_text(room_b, "OLD:")),
                            "prewritten_candidates": len(room_store.list_room_prewritten_variants(room_b)),
                            "store_rumor_price": room_store.get_room_store_items(room_b)[0]["price_cash"],
                            "good_branch_outcome": good_b["outcome"],
                        },
                        "C": {
                            "opening_day": iso(DAY2),
                            "template_version": snap_c["template_version"],
                            "package_hash": snap_c["package_hash"],
                            "root_scheduled_at": root_c["scheduled_at"],
                            "cards": len(c_texts),
                            "store_rumor_price": room_store.get_room_store_items(room_c)[0]["price_cash"],
                        },
                    },
                    "imported_card_ids": {
                        "a": imp_a["mapping"]["cards"],
                        "b": imp_b["mapping"]["cards"],
                        "c": hot["mapping"]["cards"],
                    },
                }
            )
        finally:
            for room in (room_a, room_b, room_c):
                if room is not None:
                    try:
                        await world_env.stop_room(room)
                    except Exception:
                        pass

    asyncio.run(_run())
    (world_env.tmp_path / "sample_a_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))

    # Same template's two imports remain distinct across all rooms.
    assert imp_a["mapping"]["cards"]["harbor_root"] != imp_b["mapping"]["cards"]["harbor_root"]
    assert summary["rooms"]["A"]["package_hash"] != summary["rooms"]["C"]["package_hash"]
    assert summary["rooms"]["A"]["package_hash"] == summary["rooms"]["B"]["package_hash"]
