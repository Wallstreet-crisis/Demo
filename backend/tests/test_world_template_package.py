"""P1.1 authoring package tests: v2 round-trip, local-id remapping, atomic
validation, v1 compatibility and draft/published template versions.

Every test uses the isolated temp global database from ``world_env``; no
repository-level ``global_studio.db`` or ``backend/data`` is opened.
"""
from __future__ import annotations

import copy
import json
from datetime import datetime, timezone

import pytest

from world_template_support import EPOCH, WorldEnv, world_env

from ifrontier.services import world_template as store
from ifrontier.services import world_template_templates as tpl
from ifrontier.services.world_template_common import WorldScenarioConflictError
from ifrontier.services.world_template_package import (
    MAX_CARDS,
    MAX_CHAIN_NODES_PER_ITEM,
    WorldPackageError,
    semantic_package_view,
    validate_world_package,
)


def rich_package() -> dict:
    """Authoring package exercising every field P1.1 must round-trip."""

    return {
        "format": "ifrontier.world_package",
        "format_version": 2,
        "background_story": "港口故事：一条关于罢工、断网与旧闻的样局。",
        "worldview": {
            "featured_symbols": ["AAA", "BBB"],
            "market_open_note": "开市",
            "market_close_note": "闭市",
            "holiday_note": "假日",
            "overview_note": "概览",
            "author_note": "保留未知世界观字段",
        },
        "metadata": {"author": "studio-test", "name": "Harbor Sequence", "tags": ["demo"]},
        "custom_scenario_extension": {"plot_series": "harbor", "version": 2},
        "news_store_items": [
            {
                "kind": "RUMOR",
                "price_cash": 1200.0,
                "description": "普通传闻",
                "requires_symbols": False,
                "trigger_mode": "IMMEDIATE",
                "tags": ["base"],
                "rarity": "COMMON",
                "chain_kind": None,
                "chain_defaults": {},
                "chain_tree": [],
                "enabled": True,
                "store_extension": {"shelf": "front"},
            },
            {
                "kind": "MAJOR_EVENT",
                "price_cash": 50000.0,
                "description": "链式大事件",
                "requires_symbols": True,
                "trigger_mode": "AUTO_CHAIN",
                "tags": ["chain"],
                "rarity": "EPIC",
                "chain_kind": "MAJOR_EVENT",
                "chain_defaults": {"seed": 7, "grant_count": 2, "t0_seconds": 30},
                "chain_tree": [
                    {
                        "node_id": "node_a",
                        "kind": "RUMOR",
                        "text": "链节点 A",
                        "scheduled_delay_seconds": 10,
                        "activation_prob": 1.0,
                        "symbols": ["AAA"],
                        "tags": ["leak"],
                        "truth_payload": {"impact": "up"},
                        "parent_node_id": None,
                        "card_local_id": "harbor_root",
                        "node_extension": {"step": 1},
                    },
                    {
                        "node_id": "node_b",
                        "kind": "MAJOR_EVENT",
                        "text": "链节点 B",
                        "scheduled_delay_seconds": 25,
                        "activation_prob": 0.8,
                        "symbols": ["AAA", "BBB"],
                        "tags": ["report"],
                        "truth_payload": {"impact": "high"},
                        "parent_node_id": "node_a",
                    },
                ],
                "enabled": True,
            },
        ],
        "cards": [
            {
                "local_id": "harbor_root",
                "card_id": "harbor_root",
                "kind": "MAJOR_EVENT",
                "text": "港口罢工预告：码头工会威胁下周停工。",
                "symbols": ["AAA", "BBB"],
                "tags": ["harbor", "strike"],
                "truth_payload": {"impact": "down", "sector": "shipping"},
                "image_uri": "img://harbor-root",
                "image_anchor_id": "anchor-root",
                "preset_id": "preset-root",
                "publisher_id": "author-1",
                "author_id": "author-1",
                "rarity": "LEGENDARY",
                "faction": "LABOR",
                "parent_local_id": None,
                "parent_card_id": None,
                "activation_prob": 1.0,
                "schedule": {"mode": "relative", "offset_seconds": 30},
                "scheduled_at": "2026-01-01T00:00:30+00:00",
                "success_criteria": {},
                "failure_outcome": {},
                "metadata": {"root_note": "主线起点", "follow_up_card_local_id": "harbor_good"},
                "plot_instance": {"template_key": "harbor", "instance_id": "harbor#1"},
                "variants": [
                    {
                        "local_id": "variant_root_a",
                        "variant_id": "variant_root_a",
                        "parent_variant_local_id": None,
                        "parent_variant_id": None,
                        "text": "预写版本：罢工投票仍在进行。",
                        "author_id": "author-1",
                        "metadata": {"tone": "neutral"},
                    },
                    {
                        "local_id": "variant_root_b",
                        "variant_id": "variant_root_b",
                        "parent_variant_local_id": "variant_root_a",
                        "parent_variant_id": "variant_root_a",
                        "text": "预写版本：工会已通过投票。",
                        "author_id": "author-2",
                        "metadata": {"tone": "escalated"},
                        "variant_extension": {"revision": 2},
                    },
                ],
            },
            {
                "local_id": "harbor_good",
                "card_id": "harbor_good",
                "kind": "RUMOR",
                "text": "利好：港口运营方已与工会达成临时协议。",
                "symbols": ["AAA"],
                "tags": ["harbor", "good-news"],
                "truth_payload": {"impact": "up"},
                "image_uri": None,
                "image_anchor_id": None,
                "preset_id": None,
                "publisher_id": "author-1",
                "author_id": "author-1",
                "rarity": "RARE",
                "faction": None,
                "parent_local_id": "harbor_root",
                "parent_card_id": "harbor_root",
                "activation_prob": 0.75,
                "schedule": {"mode": "relative", "offset_seconds": 90},
                "scheduled_at": "2026-01-01T00:01:30+00:00",
                "success_criteria": {
                    "world_v1": {
                        "company_state": {"symbol": "AAA", "state": "OPERATING"},
                        "requires_broadcast_card": "harbor_root",
                        "min_window_seconds": 30,
                    },
                    "report_semantics": "operating",
                    "plot_candidate": {
                        "candidate_id": "plot:aaa:harbor-good",
                        "premises": [
                            {"type": "company_state", "symbol": "AAA", "states": ["OPERATING", "DISTRESSED"]},
                            {"type": "card_success_broadcast", "card_local_id": "harbor_root", "card_id": "harbor_root"},
                        ],
                        "on_premise_failure": "CANCEL",
                        "instance": {"template_key": "harbor", "instance_id": "harbor#1"},
                    },
                    "delivery_plan": {
                        "plan_id": "plan:harbor",
                        "story_key": "harbor",
                        "steps": [
                            {
                                "step_id": "notice",
                                "version": "success",
                                "channel": "broadcast",
                                "source_card_local_id": "harbor_root",
                                "card_id": "harbor_root",
                                "delay_seconds": 30,
                                "depends_on": [],
                            }
                        ],
                    },
                },
                "failure_outcome": {
                    "text": "更正：企业已退出经营，原利好报道不再发出。",
                    "reason": "COMPANY_EXITED",
                },
                "metadata": {"branch": "good", "source_card_local_id": "harbor_root"},
                "extensions": {"author_extension": {"keep": True}},
                "variants": [
                    {
                        "local_id": "variant_good_a",
                        "variant_id": "variant_good_a",
                        "parent_variant_local_id": None,
                        "parent_variant_id": None,
                        "text": "预写版本：临时协议仍需会员批准。",
                        "author_id": "author-1",
                        "metadata": {"tone": "cautious"},
                    }
                ],
            },
            {
                "local_id": "harbor_old_news",
                "card_id": "harbor_old_news",
                "kind": "REPORT",
                "text": "旧闻回顾：五年前的同一次港口谈判。",
                "symbols": ["AAA"],
                "tags": ["harbor", "archive"],
                "truth_payload": {"impact": "neutral"},
                "image_uri": None,
                "image_anchor_id": None,
                "preset_id": None,
                "publisher_id": "author-1",
                "author_id": "author-1",
                "rarity": "UNCOMMON",
                "faction": "PRESS",
                "parent_local_id": "harbor_root",
                "parent_card_id": "harbor_root",
                "activation_prob": 1.0,
                "schedule": {"mode": "absolute", "at": "2026-12-20T12:00:00+00:00"},
                "scheduled_at": "2026-12-20T12:00:00+00:00",
                "success_criteria": {"report_semantics": "old_news"},
                "failure_outcome": {},
                "metadata": {},
            },
        ],
    }


# ---------------------------------------------------------------------------
# Round-trip / remapping / isolation
# ---------------------------------------------------------------------------


def test_full_v2_roundtrip_and_export_import_export_stability(world_env: WorldEnv) -> None:
    package = rich_package()
    result = store.import_scenario_package("scn:roundtrip:a", package, actor_id="author")
    assert result["action"] == "created"
    assert result["counts"] == {"cards": 3, "variants": 3, "store_items": 2, "chain_nodes": 2}

    exported = store.export_scenario_package("scn:roundtrip:a")
    assert exported["format_version"] == 2
    assert exported["background_story"] == package["background_story"]
    assert exported["metadata"] == package["metadata"]
    assert exported["custom_scenario_extension"] == package["custom_scenario_extension"]

    cards = {c["local_id"]: c for c in exported["cards"]}
    assert set(cards) == {"harbor_root", "harbor_good", "harbor_old_news"}
    root = cards["harbor_root"]
    # tags / rarity / faction / publisher survive (the legacy create endpoint
    # used to write tags=[] and rarity=COMMON).
    assert root["tags"] == ["harbor", "strike"]
    assert root["rarity"] == "LEGENDARY"
    assert root["faction"] == "LABOR"
    assert root["publisher_id"] == "author-1"
    assert root["image_uri"] == "img://harbor-root"
    assert root["plot_instance"] == {"template_key": "harbor", "instance_id": "harbor#1"}
    assert root["metadata"] == {"root_note": "主线起点", "follow_up_card_local_id": "harbor_good"}
    # relative schedule + preview time
    assert root["schedule"] == {"mode": "relative", "offset_seconds": 30}
    assert root["scheduled_at"] == "2026-01-01T00:00:30+00:00"
    # prewritten variants survive in order, including parent variant links.
    assert [(v["local_id"], v["parent_variant_local_id"], v["phase"], v["source"]) for v in root["variants"]] == [
        ("variant_root_a", None, "prewritten", "template"),
        ("variant_root_b", "variant_root_a", "prewritten", "template"),
    ]
    assert root["variants"][1]["text"] == "预写版本：工会已通过投票。"
    assert root["variants"][1]["variant_extension"] == {"revision": 2}
    # The same prewritten variants are also exposed as a flattened package list
    # for readers that do not walk cards; import deduplicates the two views.
    assert {v["local_id"] for v in exported["variants"]} == {
        "variant_root_a",
        "variant_root_b",
        "variant_good_a",
    }

    good = cards["harbor_good"]
    assert good["parent_local_id"] == "harbor_root"
    assert good["parent_card_id"] == "harbor_root"
    assert good["activation_prob"] == 0.75
    assert good["rarity"] == "RARE"
    assert "faction" in good and good["faction"] is None
    sc = good["success_criteria"]
    assert sc["world_v1"]["company_state"] == {"symbol": "AAA", "state": "OPERATING"}
    assert sc["world_v1"]["requires_broadcast_card"] == "harbor_root"
    assert sc["world_v1"]["min_window_seconds"] == 30
    assert sc["report_semantics"] == "operating"
    assert sc["plot_candidate"]["premises"][1]["card_local_id"] == "harbor_root"
    assert sc["plot_candidate"]["premises"][1]["card_id"] == "harbor_root"
    assert sc["delivery_plan"]["steps"][0]["source_card_local_id"] == "harbor_root"
    assert sc["delivery_plan"]["steps"][0]["card_id"] == "harbor_root"
    assert good["failure_outcome"] == {
        "text": "更正：企业已退出经营，原利好报道不再发出。",
        "reason": "COMPANY_EXITED",
    }
    assert good["metadata"]["source_card_local_id"] == "harbor_root"
    # Unknown card-level extension fields are preserved at the card top level.
    assert good["author_extension"] == {"keep": True}

    old = cards["harbor_old_news"]
    assert old["schedule"] == {"mode": "absolute", "at": "2026-12-20T12:00:00+00:00"}
    assert old["success_criteria"] == {"report_semantics": "old_news"}

    # chain_tree node ids are exported back to package-local ids, parent links kept.
    chain_item = next(i for i in exported["news_store_items"] if i["kind"] == "MAJOR_EVENT")
    assert chain_item["chain_tree"][0]["node_id"] == "node_a"
    assert chain_item["chain_tree"][1]["node_id"] == "node_b"
    assert chain_item["chain_tree"][1]["parent_node_id"] == "node_a"
    assert chain_item["chain_tree"][0]["node_extension"] == {"step": 1}
    immediate = next(i for i in exported["news_store_items"] if i["kind"] == "RUMOR")
    assert immediate["store_extension"] == {"shelf": "front"}

    # Import the export into a third scenario and export again: semantic equality.
    third = store.import_scenario_package("scn:roundtrip:c", exported, actor_id="author")
    assert third["action"] == "created"
    exported_third = store.export_scenario_package("scn:roundtrip:c")
    assert semantic_package_view(exported) == semantic_package_view(exported_third)

    # Same package re-imported into the same scenario is idempotent.
    again = store.import_scenario_package("scn:roundtrip:a", package, actor_id="author")
    assert again["action"] == "unchanged"
    assert again["mapping"] == result["mapping"]
    assert semantic_package_view(store.export_scenario_package("scn:roundtrip:a")) == semantic_package_view(exported)


def test_two_scenarios_do_not_share_card_variant_or_chain_ids(world_env: WorldEnv) -> None:
    package = rich_package()
    first = store.import_scenario_package("scn:iso:a", package, actor_id="author")
    second = store.import_scenario_package("scn:iso:b", package, actor_id="author")
    map_a = first["mapping"]["cards"]
    map_b = second["mapping"]["cards"]
    assert set(map_a) == set(map_b) == {"harbor_root", "harbor_good", "harbor_old_news"}
    for local in map_a:
        assert map_a[local] != map_b[local], local
    assert first["mapping"]["variants"]["variant_root_a"] != second["mapping"]["variants"]["variant_root_a"]

    # Editing the second import must not mutate the first (the old INSERT OR
    # REPLACE by raw card_id overwrote the first scenario's main rows).
    edited = store.export_scenario_package("scn:iso:b")
    for card in edited["cards"]:
        if card["local_id"] == "harbor_root":
            card["text"] = "B 场景改稿"
    replaced = store.import_scenario_package("scn:iso:b", edited, actor_id="author")
    assert replaced["action"] == "replaced"
    a_again = store.export_scenario_package("scn:iso:a")
    assert next(c for c in a_again["cards"] if c["local_id"] == "harbor_root")["text"] == "港口罢工预告：码头工会威胁下周停工。"
    assert semantic_package_view(a_again) == semantic_package_view(store.export_scenario_package("scn:iso:a"))
    b_again = store.export_scenario_package("scn:iso:b")
    assert next(c for c in b_again["cards"] if c["local_id"] == "harbor_root")["text"] == "B 场景改稿"

    # Cross-check raw rows in the global DB: all ids are scenario-scoped and
    # every internal reference points at ids belonging to the same scenario.
    conn = world_env.global_conn
    try:
        rows_a = [dict(r) for r in conn.execute("SELECT * FROM news WHERE scenario_id = ?", ("scn:iso:a",)).fetchall()]
        rows_b = [dict(r) for r in conn.execute("SELECT * FROM news WHERE scenario_id = ?", ("scn:iso:b",)).fetchall()]
        assert {r["card_id"] for r in rows_a} == set(map_a.values()) | {r["card_id"] for r in rows_a if r["variant_id"] is not None}
        for rows, mapping in ((rows_a, map_a), (rows_b, map_b)):
            main = {r["card_id"]: r for r in rows if r["variant_id"] is None}
            assert set(main) == set(mapping.values())
            root_id = mapping["harbor_root"]
            good_id = mapping["harbor_good"]
            assert main[good_id]["parent_card_id"] == root_id
            sc_a = json.loads(main[good_id]["success_criteria_json"])
            assert sc_a["world_v1"]["requires_broadcast_card"] == root_id
            assert sc_a["plot_candidate"]["premises"][1]["card_local_id"] == root_id
            assert sc_a["plot_candidate"]["premises"][1]["card_id"] == root_id
            assert sc_a["delivery_plan"]["steps"][0]["source_card_local_id"] == root_id
            assert sc_a["delivery_plan"]["steps"][0]["card_id"] == root_id
            root_meta = json.loads(main[root_id]["truth_payload_json"])
            assert root_meta == {"impact": "down", "sector": "shipping"}
            # variant rows point at mapped card & parent variant ids
            variants = {r["variant_id"]: r for r in rows if r["variant_id"] is not None}
            va = first["mapping"]["variants"] if mapping is map_a else second["mapping"]["variants"]
            vroot = variants[va["variant_root_b"]]
            assert vroot["card_id"] == root_id
            assert vroot["parent_variant_id"] == va["variant_root_a"]
            assert variants[va["variant_good_a"]]["card_id"] == good_id
            # chain_tree node ids are scenario-scoped and parent references map
            store_items = json.loads(
                conn.execute(
                    "SELECT news_store_items_json FROM news_scenario_meta WHERE scenario_id = ?",
                    ("scn:iso:a" if mapping is map_a else "scn:iso:b",),
                ).fetchone()["news_store_items_json"]
            )
            chain = next(i for i in store_items if i["kind"] == "MAJOR_EVENT")["chain_tree"]
            assert chain[0]["node_id"] != "node_a" and chain[1]["node_id"] != "node_b"
            assert chain[1]["parent_node_id"] == chain[0]["node_id"]
            assert chain[0]["card_local_id"] == root_id
            assert chain[0]["card_id"] == root_id
        # chain node ids differ between scenarios
        meta_a = json.loads(
            conn.execute("SELECT news_store_items_json FROM news_scenario_meta WHERE scenario_id = ?", ("scn:iso:a",)).fetchone()[0]
        )
        meta_b = json.loads(
            conn.execute("SELECT news_store_items_json FROM news_scenario_meta WHERE scenario_id = ?", ("scn:iso:b",)).fetchone()[0]
        )
        chain_a = next(i for i in meta_a if i["kind"] == "MAJOR_EVENT")["chain_tree"]
        chain_b = next(i for i in meta_b if i["kind"] == "MAJOR_EVENT")["chain_tree"]
        assert chain_a[0]["node_id"] != chain_b[0]["node_id"]
    finally:
        conn.close()


def test_on_conflict_semantics(world_env: WorldEnv) -> None:
    first_pkg = rich_package()
    store.import_scenario_package("scn:conflict", first_pkg, actor_id="author")
    changed = rich_package()
    changed["background_story"] = "不同内容"
    with pytest.raises(WorldScenarioConflictError):
        store.import_scenario_package("scn:conflict", changed, on_conflict="error")
    skipped = store.import_scenario_package("scn:conflict", changed, on_conflict="skip")
    assert skipped["action"] == "skipped"
    assert store.export_scenario_package("scn:conflict")["background_story"] == first_pkg["background_story"]
    replaced = store.import_scenario_package("scn:conflict", changed, on_conflict="replace")
    assert replaced["action"] == "replaced"
    assert store.export_scenario_package("scn:conflict")["background_story"] == "不同内容"
    # Same content with a different source scenario id still hashes identical.
    changed_again = copy.deepcopy(changed)
    unchanged = store.import_scenario_package("scn:conflict", changed_again, actor_id="author")
    assert unchanged["action"] == "unchanged"


# ---------------------------------------------------------------------------
# Validation / atomicity
# ---------------------------------------------------------------------------


def _bad_packages() -> list[tuple[str, dict]]:
    base = rich_package()
    cases: list[tuple[str, dict]] = []

    p = copy.deepcopy(base)
    p["cards"][1]["local_id"] = "harbor_root"
    p["cards"][1]["card_id"] = "harbor_root"
    cases.append(("DUPLICATE_CARD_ID", p))

    p = copy.deepcopy(base)
    p["cards"][0]["variants"][1]["local_id"] = "variant_root_a"
    p["cards"][0]["variants"][1]["variant_id"] = "variant_root_a"
    cases.append(("DUPLICATE_VARIANT_ID", p))

    p = copy.deepcopy(base)
    p["cards"][1]["parent_local_id"] = "missing_card"
    p["cards"][1]["parent_card_id"] = "missing_card"
    cases.append(("CARD_PARENT_MISSING", p))

    p = copy.deepcopy(base)
    p["cards"][0]["parent_local_id"] = "harbor_good"
    p["cards"][0]["parent_card_id"] = "harbor_good"
    cases.append(("CARD_PARENT_CYCLE", p))

    p = copy.deepcopy(base)
    p["cards"][1]["success_criteria"]["world_v1"]["requires_broadcast_card"] = "missing_card"
    cases.append(("DANGLING_CARD_REFERENCE", p))

    p = copy.deepcopy(base)
    p["cards"][1]["success_criteria"]["world_v1"]["excludes_broadcast_card"] = "missing_card"
    cases.append(("DANGLING_CARD_REFERENCE", p))

    p = copy.deepcopy(base)
    p["news_store_items"][1]["chain_tree"][0]["card_local_id"] = "missing_card"
    p["news_store_items"][1]["chain_tree"][0].pop("card_id", None)
    cases.append(("DANGLING_CARD_REFERENCE", p))

    p = copy.deepcopy(base)
    p["cards"][0]["parent_local_id"] = "harbor_root"
    p["cards"][0]["parent_card_id"] = "harbor_root"
    cases.append(("CARD_PARENT_SELF", p))

    p = copy.deepcopy(base)
    p["cards"][1]["success_criteria"]["plot_candidate"]["premises"][1]["card_local_id"] = "missing_card"
    p["cards"][1]["success_criteria"]["plot_candidate"]["premises"][1]["card_id"] = "missing_card"
    cases.append(("DANGLING_CARD_REFERENCE", p))

    p = copy.deepcopy(base)
    p["cards"][1]["success_criteria"]["delivery_plan"]["steps"][0]["source_card_local_id"] = "missing_card"
    p["cards"][1]["success_criteria"]["delivery_plan"]["steps"][0]["card_id"] = "missing_card"
    cases.append(("DANGLING_CARD_REFERENCE", p))

    p = copy.deepcopy(base)
    p["news_store_items"][1]["chain_tree"][1]["node_id"] = "node_a"
    cases.append(("DUPLICATE_CHAIN_NODE_ID", p))

    p = copy.deepcopy(base)
    p["news_store_items"][1]["chain_tree"][1]["parent_node_id"] = "missing_node"
    cases.append(("CHAIN_PARENT_MISSING", p))

    p = copy.deepcopy(base)
    p["news_store_items"][1]["chain_tree"][0]["parent_node_id"] = "node_b"
    cases.append(("CHAIN_CYCLE", p))

    p = copy.deepcopy(base)
    p["cards"][0]["variants"][0]["parent_variant_local_id"] = "missing_variant"
    p["cards"][0]["variants"][0]["parent_variant_id"] = "missing_variant"
    cases.append(("VARIANT_PARENT_MISSING", p))

    p = copy.deepcopy(base)
    p["cards"][0]["variants"][0]["parent_variant_local_id"] = "variant_root_b"
    p["cards"][0]["variants"][0]["parent_variant_id"] = "variant_root_b"
    cases.append(("VARIANT_PARENT_CYCLE", p))

    p = copy.deepcopy(base)
    p["cards"][1]["schedule"] = {"mode": "relative", "offset_seconds": -5}
    cases.append(("SCHEDULE_OFFSET_OUT_OF_RANGE", p))

    p = copy.deepcopy(base)
    p["cards"][1]["schedule"] = {"mode": "relative", "offset_seconds": 10**12}
    cases.append(("SCHEDULE_OFFSET_OUT_OF_RANGE", p))

    p = copy.deepcopy(base)
    p["cards"][1]["schedule"] = {"mode": "absolute", "at": "not-a-date"}
    cases.append(("INVALID_SCHEDULE_TIME", p))

    p = copy.deepcopy(base)
    p["format_version"] = 99
    cases.append(("UNSUPPORTED_FORMAT_VERSION", p))

    p = copy.deepcopy(base)
    p["cards"] = [
        {"local_id": f"bulk{i}", "kind": "RUMOR", "text": "x", "schedule": {"mode": "relative", "offset_seconds": i}}
        for i in range(MAX_CARDS + 1)
    ]
    p["news_store_items"] = []
    cases.append(("CARDS_TOO_MANY", p))

    p = copy.deepcopy(base)
    p["news_store_items"][1]["chain_tree"] = [
        {"node_id": f"n{i}", "kind": "RUMOR", "text": "x", "parent_node_id": None}
        for i in range(MAX_CHAIN_NODES_PER_ITEM + 1)
    ]
    cases.append(("CHAIN_TREE_TOO_LARGE", p))

    return cases


def test_invalid_packages_are_rejected_atomically_with_readable_report(world_env: WorldEnv) -> None:
    # Seed one valid scenario to prove a failed import never half-overwrites it.
    store.import_scenario_package("scn:atomic", rich_package(), actor_id="author")
    before = store.export_scenario_package("scn:atomic")

    for expected_code, bad in _bad_packages():
        report = validate_world_package(bad)
        assert report["ok"] is False, expected_code
        assert report["errors"], expected_code
        for issue in report["errors"]:
            assert issue["code"] and issue["message"] and "path" in issue
        assert any(issue["code"] == expected_code for issue in report["errors"]), (
            expected_code,
            [i["code"] for i in report["errors"]],
        )
        with pytest.raises(WorldPackageError) as excinfo:
            store.import_scenario_package("scn:atomic", bad, actor_id="author")
        assert excinfo.value.errors
        with pytest.raises(WorldPackageError):
            store.import_scenario_package("scn:brand-new-bad", bad, actor_id="author")

    # Existing scenario untouched after every rejected import.
    assert semantic_package_view(store.export_scenario_package("scn:atomic")) == semantic_package_view(before)
    conn = world_env.global_conn
    try:
        assert conn.execute("SELECT COUNT(*) FROM news WHERE scenario_id = 'scn:brand-new-bad'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM news_scenario_meta WHERE scenario_id = 'scn:brand-new-bad'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM world_scenario_templates WHERE scenario_id = 'scn:brand-new-bad'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM world_scenario_ref_map WHERE scenario_id = 'scn:brand-new-bad'").fetchone()[0] == 0
    finally:
        conn.close()


def test_v1_package_is_accepted_and_upgraded(world_env: WorldEnv) -> None:
    legacy = {
        "scenario_id": "legacy_src",
        "background_story": "v1 旧包",
        "worldview": {"featured_symbols": ["AAA"]},
        "news_store_items": [
            {
                "kind": "RUMOR",
                "price_cash": 100,
                "description": "legacy",
                "trigger_mode": "IMMEDIATE",
                "tags": [],
                "rarity": "COMMON",
                "chain_tree": [],
                "enabled": True,
            }
        ],
        "cards": [
            {
                "card_id": "legacy_root",
                "kind": "RUMOR",
                "text": "旧主卡",
                "symbols": ["AAA"],
                "tags": ["legacy"],
                "parent_card_id": None,
                "activation_prob": 1.0,
                "scheduled_at": "2026-01-02T03:04:05+00:00",
            },
            {
                "card_id": "legacy_child",
                "kind": "MAJOR_EVENT",
                "text": "旧子卡",
                "symbols": ["AAA"],
                "tags": ["legacy", "child"],
                "parent_card_id": "legacy_root",
                "activation_prob": 0.5,
                "scheduled_at": "2026-01-02T04:00:00+00:00",
                "success_criteria": {"world_v1": {"requires_broadcast_card": "legacy_root"}},
                "failure_outcome": {"text": "旧失败稿"},
            },
        ],
        "variants": [
            {
                "card_id": "legacy_root",
                "variant_id": "legacy_variant_1",
                "parent_variant_id": None,
                "text": "旧预写变体",
        "author_id": "legacy-author",
            }
        ],
    }
    result = store.import_scenario_package("scn:legacy", legacy, actor_id="author")
    assert result["action"] == "created"
    exported = store.export_scenario_package("scn:legacy")
    assert exported["format_version"] == 2
    cards = {c["local_id"]: c for c in exported["cards"]}
    root = cards["legacy_root"]
    child = cards["legacy_child"]
    assert root["schedule"] == {"mode": "absolute", "at": "2026-01-02T03:04:05+00:00"}
    assert child["parent_local_id"] == "legacy_root"
    assert child["success_criteria"]["world_v1"]["requires_broadcast_card"] == "legacy_root"
    assert child["failure_outcome"] == {"text": "旧失败稿"}
    assert [v["local_id"] for v in root["variants"]] == ["legacy_variant_1"]
    assert root["variants"][0]["text"] == "旧预写变体"
    assert root["variants"][0]["phase"] == "prewritten"

    # Deterministic UUIDv5 ids were allocated for the new scenario; the local
    # ids in the export remain the legacy ids.
    assert result["mapping"]["cards"]["legacy_root"] != "legacy_root"
    assert result["mapping"]["cards"]["legacy_child"] != "legacy_child"


def test_default_template_is_v2_with_relative_schedules(world_env: WorldEnv) -> None:
    from ifrontier.app.news_studio_defaults import get_default_scenario_template

    template = get_default_scenario_template()
    assert template["format_version"] == 2
    assert template["cards"]
    assert all(card.get("schedule", {}).get("mode") == "relative" for card in template["cards"])
    # legacy preview fields remain for Studio graph layout
    assert all(card.get("scheduled_at") for card in template["cards"])
    assert any(item.get("chain_tree") for item in template["news_store_items"])
    result = store.import_scenario_package("scn:default-template", template, actor_id="author")
    assert result["counts"]["cards"] == len(template["cards"])
    exported = store.export_scenario_package("scn:default-template")
    assert all(card["schedule"]["mode"] == "relative" for card in exported["cards"])
    assert semantic_package_view(exported) == semantic_package_view(
        store.export_scenario_package("scn:default-template")
    )


# ---------------------------------------------------------------------------
# Template drafts and published versions
# ---------------------------------------------------------------------------


def test_template_draft_publish_versions_and_idempotence(world_env: WorldEnv) -> None:
    package = rich_package()
    draft = tpl.save_template_draft("tpl:harbor", package, actor_id="author", name="Harbor", description="v1")
    assert draft["action"] == "draft_saved"
    assert draft["lifecycle"]["status"] == "draft"
    assert draft["lifecycle"]["current_version"] == 0

    published = tpl.publish_template_version("tpl:harbor", actor_id="author", note="first")
    assert published["action"] == "published"
    assert published["version"] == 1
    assert published["lifecycle"]["status"] == "published"
    assert published["lifecycle"]["has_unpublished_draft"] is False
    v1 = tpl.export_template_package("tpl:harbor")
    assert v1["template"]["template_id"] == "tpl:harbor"
    assert v1["template"]["version"] == 1
    assert v1["cards"][0]["text"] == package["cards"][0]["text"]

    # Re-publishing identical content is idempotent (no version inflation).
    again = tpl.publish_template_version("tpl:harbor", note="again")
    assert again["action"] == "unchanged" and again["version"] == 1

    # Hot-edit draft: published v1 must stay byte-for-byte the old content.
    edited = copy.deepcopy(package)
    edited["cards"][0]["text"] = "第二版：罢工已经开始。"
    edited["background_story"] = "第二版背景"
    saved = tpl.save_template_draft("tpl:harbor", edited, actor_id="author")
    assert saved["action"] == "draft_saved"
    assert saved["lifecycle"]["has_unpublished_draft"] is True
    assert tpl.export_template_package("tpl:harbor")["cards"][0]["text"] == package["cards"][0]["text"]
    draft_export = tpl.export_template_package("tpl:harbor", scope="draft")
    assert draft_export["cards"][0]["text"] == "第二版：罢工已经开始。"
    assert draft_export["template"]["draft"] is True

    published2 = tpl.publish_template_version("tpl:harbor", actor_id="author", note="second")
    assert published2["action"] == "published" and published2["version"] == 2
    assert tpl.export_template_package("tpl:harbor", version=1)["cards"][0]["text"] == package["cards"][0]["text"]
    assert tpl.export_template_package("tpl:harbor", version=2)["cards"][0]["text"] == "第二版：罢工已经开始。"
    assert [v["version"] for v in tpl.list_template_versions("tpl:harbor")] == [1, 2]
    assert [t["template_id"] for t in tpl.list_templates()] == ["tpl:harbor"]
    assert tpl.get_template("tpl:harbor")["lifecycle"]["current_version"] == 2

    # Package import as template: create -> idempotent -> conflict/skip.
    imported = tpl.import_template_package(package, template_id="tpl:imported", actor_id="author", publish=True)
    assert imported["action"] == "published" and imported["version"] == 1
    idem = tpl.import_template_package(package, template_id="tpl:imported", actor_id="author", publish=True)
    assert idem["action"] == "unchanged"
    with pytest.raises(WorldScenarioConflictError):
        tpl.import_template_package(edited, template_id="tpl:imported", actor_id="author", on_conflict="error")
    skipped = tpl.import_template_package(edited, template_id="tpl:imported", actor_id="author", on_conflict="skip")
    assert skipped["action"] == "skipped"
    assert tpl.export_template_package("tpl:imported")["cards"][0]["text"] == package["cards"][0]["text"]
    replaced = tpl.import_template_package(edited, template_id="tpl:imported", actor_id="author", publish=True)
    assert replaced["action"] == "published" and replaced["version"] == 2

    # Template version export can seed a scenario without touching the source.
    seeded = store.import_scenario_package("scn:from-template", tpl.export_template_package("tpl:harbor", version=1))
    assert seeded["action"] == "created"
    assert store.export_scenario_package("scn:from-template")["cards"][0]["text"] == package["cards"][0]["text"]
