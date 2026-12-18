"""HTTP tests for the additive ``/world-studio/*`` router.

The legacy ``/global/studio/*`` routes are wired by the lead; these tests mount
only the new router on a minimal FastAPI app so they do not depend on the
default app lifespan, auth middleware or the repository-level default room.
"""
from __future__ import annotations

import copy
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from world_template_support import (
    EPOCH,
    WorldEnv,
    iso,
    pending_ids,
    sample_package,
    world_env,
)

from ifrontier.app.world_studio_api import router
from ifrontier.services import world_template as store
from ifrontier.services import world_template_room as room_store


@pytest.fixture
def api_client(world_env: WorldEnv):
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        yield client, world_env


@pytest.fixture
def legacy_api_client(world_env: WorldEnv):
    """Minimal app hosting the lead-wired legacy ``/global/studio/news/*`` routes."""

    from ifrontier.app.api import router as legacy_router

    app = FastAPI()
    app.include_router(legacy_router)
    with TestClient(app) as client:
        yield client, world_env


def test_package_validate_and_scenario_routes(api_client) -> None:
    client, env = api_client
    good = sample_package()

    ok = client.post("/world-studio/packages/validate", json={"package": good})
    assert ok.status_code == 200, ok.text
    assert ok.json() == {"ok": True, "errors": [], "warnings": []}

    bad = copy.deepcopy(good)
    bad["cards"][1]["parent_local_id"] = "missing"
    bad["cards"][1]["parent_card_id"] = "missing"
    resp = client.post("/world-studio/packages/validate", json={"package": bad})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is False
    assert any(e["code"] == "CARD_PARENT_MISSING" and "missing" in e["message"] for e in body["errors"])

    # Scenario import / export / meta / metadata / delete.
    imported = client.post(
        "/world-studio/scenarios/scn:api/package",
        json={"actor_id": "author", "package": good},
    )
    assert imported.status_code == 200, imported.text
    body = imported.json()
    assert body["action"] == "created"
    assert body["counts"]["cards"] == 3
    assert body["mapping"]["cards"]["harbor_root"]

    again = client.post(
        "/world-studio/scenarios/scn:api/package",
        json={"actor_id": "author", "package": good},
    )
    assert again.status_code == 200
    assert again.json()["action"] == "unchanged"

    exported = client.get("/world-studio/scenarios/scn:api/package")
    assert exported.status_code == 200, exported.text
    pkg = exported.json()
    assert pkg["format_version"] == 2
    assert {c["local_id"] for c in pkg["cards"]} == {"harbor_root", "harbor_good", "harbor_old"}
    assert all(c["parent_card_id"] in (None, "harbor_root") for c in pkg["cards"])

    meta = client.get("/world-studio/scenarios/scn:api/meta")
    assert meta.status_code == 200
    assert meta.json()["background_story"] == good["background_story"]
    assert meta.json()["news_store_items"][0]["price_cash"] == 500.0

    updated = client.put(
        "/world-studio/scenarios/scn:api/metadata",
        json={
            "actor_id": "author",
            "metadata": {"author": "api-test", "note": "kept"},
            "extensions": {"series": {"name": "harbor", "part": 2}},
        },
    )
    assert updated.status_code == 200, updated.text
    pkg2 = client.get("/world-studio/scenarios/scn:api/package").json()
    assert pkg2["metadata"] == {"author": "api-test", "note": "kept"}
    assert pkg2["series"] == {"name": "harbor", "part": 2}

    # Content conflict semantics.
    changed = copy.deepcopy(good)
    changed["background_story"] = "changed"
    conflict = client.post(
        "/world-studio/scenarios/scn:api/package",
        json={"actor_id": "author", "package": changed, "on_conflict": "error"},
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["detail"]["code"] == "conflict"
    skipped = client.post(
        "/world-studio/scenarios/scn:api/package",
        json={"actor_id": "author", "package": changed, "on_conflict": "skip"},
    )
    assert skipped.status_code == 200
    assert skipped.json()["action"] == "skipped"
    assert client.get("/world-studio/scenarios/scn:api/package").json()["background_story"] == good["background_story"]

    # Invalid package is rejected with a readable report and no partial write.
    invalid = client.post(
        "/world-studio/scenarios/scn:api/package",
        json={"actor_id": "author", "package": bad},
    )
    assert invalid.status_code == 422, invalid.text
    detail = invalid.json()["detail"]
    assert detail["code"] == "world_package_invalid"
    assert any(e["code"] == "CARD_PARENT_MISSING" for e in detail["report"]["errors"])
    assert client.get("/world-studio/scenarios/scn:api/package").json()["background_story"] == good["background_story"]

    deleted = client.delete("/world-studio/scenarios/scn:api")
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] == "scn:api"
    empty = client.get("/world-studio/scenarios/scn:api/package").json()
    assert empty["cards"] == []
    assert empty["background_story"] == ""


def test_template_routes_draft_publish_versions_and_errors(api_client) -> None:
    client, _env = api_client
    pkg = sample_package()

    missing = client.get("/world-studio/templates/tpl:nope")
    assert missing.status_code == 404
    no_draft = client.post("/world-studio/templates/tpl:nope/publish", json={"actor_id": "author"})
    assert no_draft.status_code == 404

    draft = client.put(
        "/world-studio/templates/tpl:api/draft",
        json={"actor_id": "author", "package": pkg, "name": "API Harbor"},
    )
    assert draft.status_code == 200, draft.text
    assert draft.json()["action"] == "draft_saved"
    assert draft.json()["lifecycle"]["status"] == "draft"
    assert draft.json()["lifecycle"]["has_unpublished_draft"] is False

    published = client.post(
        "/world-studio/templates/tpl:api/publish",
        json={"actor_id": "author", "note": "v1"},
    )
    assert published.status_code == 200, published.text
    assert published.json()["action"] == "published"
    assert published.json()["version"] == 1

    versions = client.get("/world-studio/templates/tpl:api/versions").json()
    assert [v["version"] for v in versions["versions"]] == [1]
    listed = client.get("/world-studio/templates").json()["templates"]
    assert listed[0]["template_id"] == "tpl:api"
    assert listed[0]["current_version"] == 1

    published_v1 = client.get("/world-studio/templates/tpl:api/export").json()
    assert published_v1["template"]["version"] == 1
    assert published_v1["cards"][0]["text"] == pkg["cards"][0]["text"]

    edited = copy.deepcopy(pkg)
    edited["cards"][0]["text"] = "V2 API root"
    saved = client.put(
        "/world-studio/templates/tpl:api/draft",
        json={"actor_id": "author", "package": edited},
    )
    assert saved.status_code == 200
    assert saved.json()["lifecycle"]["has_unpublished_draft"] is True
    # Published export stays at v1; draft export sees the edit.
    assert client.get("/world-studio/templates/tpl:api/export").json()["cards"][0]["text"] == pkg["cards"][0]["text"]
    draft_pkg = client.get("/world-studio/templates/tpl:api/export", params={"scope": "draft"}).json()
    assert draft_pkg["cards"][0]["text"] == "V2 API root"
    assert draft_pkg["template"]["draft"] is True

    published2 = client.post("/world-studio/templates/tpl:api/publish", json={"actor_id": "author"})
    assert published2.status_code == 200
    assert published2.json()["version"] == 2
    assert client.get("/world-studio/templates/tpl:api/export", params={"version": 1}).json()["cards"][0]["text"] == pkg["cards"][0]["text"]
    assert client.get("/world-studio/templates/tpl:api/export", params={"version": 2}).json()["cards"][0]["text"] == "V2 API root"
    # Unchanged republish does not create version 3.
    republish = client.post("/world-studio/templates/tpl:api/publish", json={"actor_id": "author"})
    assert republish.status_code == 200
    assert republish.json()["action"] == "unchanged" and republish.json()["version"] == 2

    # Import route + conflict.
    imported = client.post(
        "/world-studio/templates/import",
        json={"actor_id": "author", "package": pkg, "template_id": "tpl:imported", "publish": True},
    )
    assert imported.status_code == 200, imported.text
    assert imported.json()["action"] == "published" and imported.json()["version"] == 1
    conflict = client.post(
        "/world-studio/templates/import",
        json={
            "actor_id": "author",
            "package": edited,
            "template_id": "tpl:imported",
            "on_conflict": "error",
        },
    )
    assert conflict.status_code == 409

    # Bad package on draft -> 422 with readable report.
    bad = copy.deepcopy(pkg)
    bad["cards"][0]["variants"][1]["parent_variant_id"] = "missing"
    bad["cards"][0]["variants"][1]["parent_variant_local_id"] = "missing"
    bad_resp = client.put(
        "/world-studio/templates/tpl:bad/draft",
        json={"actor_id": "author", "package": bad},
    )
    assert bad_resp.status_code == 422
    assert any(
        e["code"] == "VARIANT_PARENT_MISSING" for e in bad_resp.json()["detail"]["report"]["errors"]
    )
    # Failed draft must not create the template.
    assert client.get("/world-studio/templates/tpl:bad").status_code == 404


def test_room_routes_expose_snapshot_lifecycle_and_prewritten_candidates(api_client) -> None:
    client, env = api_client
    pkg = sample_package()
    store.import_scenario_package("scn:room-api", pkg, actor_id="author")
    room = env.create_room(scenario_id="scn:room-api", epoch=EPOCH)
    env.initialize_room(room)

    snap = client.get(f"/world-studio/rooms/{room}/snapshot")
    assert snap.status_code == 200, snap.text
    body = snap.json()
    assert body["snapshot"]["source_scenario_id"] == "scn:room-api"
    assert body["snapshot"]["time_base"]["logical_start_utc"] == iso(EPOCH)
    assert body["narrative"]["background_story"] == pkg["background_story"]

    lifecycle = client.get(f"/world-studio/rooms/{room}/lifecycle")
    assert lifecycle.status_code == 200
    lc = lifecycle.json()
    assert len(lc["cards"]) == 3
    assert lc["summary"]["generated"] == 0
    root_state = next(c for c in lc["cards"] if c["local_id"] == "harbor_root")
    assert root_state["stage"] == "draft"
    assert root_state["counts"] == {"prewritten_variants": 2, "runtime_variants": 0}
    assert all(v["phase"] == "prewritten" for v in root_state["prewritten_variants"])

    prewritten = client.get(f"/world-studio/rooms/{room}/prewritten-variants")
    assert prewritten.status_code == 200
    variants = prewritten.json()["variants"]
    assert len(variants) == 4
    assert all(v["phase"] == "prewritten" and v["source"] == "template" for v in variants)

    stored = client.get(f"/world-studio/rooms/{room}/store")
    assert stored.status_code == 200
    assert stored.json()["source"] == "snapshot"
    assert stored.json()["store_items"][0]["price_cash"] == 500.0

    # Explicit reload route returns snapshot/previous/counts.
    reloaded = client.post(
        f"/world-studio/rooms/{room}/reload",
        json={"actor_id": "author", "scenario_id": "scn:room-api"},
    )
    assert reloaded.status_code == 200, reloaded.text
    assert reloaded.json()["action"] == "reloaded"
    assert reloaded.json()["previous"]["package_hash"]

    # Invalid package for a room is rejected with no snapshot replacement.
    bad = copy.deepcopy(pkg)
    bad["news_store_items"][1]["chain_tree"][0]["parent_node_id"] = "missing"
    bad_resp = client.post(
        f"/world-studio/rooms/{room}/template",
        json={"actor_id": "author", "package": bad},
    )
    assert bad_resp.status_code == 422
    assert client.get(f"/world-studio/rooms/{room}/snapshot").json()["snapshot"]["package_hash"] == body["snapshot"]["package_hash"]

    # Unknown room / no snapshot errors.
    assert client.get("/world-studio/rooms/no-such-room/snapshot").status_code == 404
    bare = env.create_room(room_id="wt-api-bare")
    assert client.get(f"/world-studio/rooms/{bare}/snapshot").status_code == 404
    assert client.get(f"/world-studio/rooms/{bare}/lifecycle").status_code == 200
    assert client.get(f"/world-studio/rooms/{bare}/lifecycle").json()["cards"] == []


def test_legacy_global_studio_routes_roundtrip_v2_package_into_room(legacy_api_client) -> None:
    """The lead-wired old routes must expose the full v2 shape end-to-end."""

    client, env = legacy_api_client
    scenario = "scn:legacy-api"
    patch = client.patch(
        f"/global/studio/news/scenarios/{scenario}/meta",
        json={
            "actor_id": "author",
            "background_story": "旧路由 v2 场景",
            "worldview": {
                "featured_symbols": ["AAA"],
                "market_open_note": "open",
                "market_close_note": "close",
                "holiday_note": "holiday",
                "overview_note": "overview",
            },
            "news_store_items": [
                {
                    "kind": "MAJOR_EVENT",
                    "price_cash": 5000.0,
                    "description": "旧路由链",
                    "requires_symbols": False,
                    "trigger_mode": "AUTO_CHAIN",
                    "tags": ["chain"],
                    "rarity": "EPIC",
                    "chain_kind": "MAJOR_EVENT",
                    "chain_defaults": {"seed": 5},
                    "chain_tree": [
                        {
                            "node_id": "old_node_1",
                            "kind": "RUMOR",
                            "text": "旧链节点一",
                            "scheduled_delay_seconds": 10,
                            "activation_prob": 1.0,
                            "parent_node_id": None,
                        },
                        {
                            "node_id": "old_node_2",
                            "kind": "MAJOR_EVENT",
                            "text": "旧链节点二",
                            "scheduled_delay_seconds": 20,
                            "activation_prob": 1.0,
                            "parent_node_id": "old_node_1",
                        },
                    ],
                    "enabled": True,
                }
            ],
        },
    )
    assert patch.status_code == 200, patch.text

    root_resp = client.post(
        "/global/studio/news/cards",
        json={
            "actor_id": "author",
            "kind": "MAJOR_EVENT",
            "text": "旧路由根卡：港口罢工。",
            "symbols": ["AAA"],
            "tags": ["a", "b"],
            "rarity": "EPIC",
            "faction": "GOV",
            "scenario_id": scenario,
            "scheduled_at": "2026-12-20T09:00:00+00:00",
        },
    )
    assert root_resp.status_code == 200, root_resp.text
    root_id = root_resp.json()["card_id"]
    child_resp = client.post(
        "/global/studio/news/cards",
        json={
            "actor_id": "author",
            "kind": "RUMOR",
            "text": "旧路由子卡：利好跟进。",
            "symbols": ["AAA"],
            "tags": ["child"],
            "rarity": "RARE",
            "faction": None,
            "scenario_id": scenario,
            "parent_card_id": root_id,
            "activation_prob": 0.75,
            "scheduled_at": "2026-12-20T09:01:00+00:00",
            "success_criteria": {"world_v1": {"requires_broadcast_card": root_id}},
            "failure_outcome": {"text": "旧路由子卡失败稿"},
        },
    )
    assert child_resp.status_code == 200, child_resp.text
    child_id = child_resp.json()["card_id"]

    v1 = client.post(
        "/global/studio/news/variants/emit",
        json={"card_id": root_id, "author_id": "author", "text": "旧路由预写 A"},
    )
    assert v1.status_code == 200, v1.text
    v1_id = v1.json()["variant_id"]
    v2 = client.post(
        "/global/studio/news/variants/emit",
        json={
            "card_id": root_id,
            "author_id": "author",
            "text": "旧路由预写 B",
            "parent_variant_id": v1_id,
        },
    )
    assert v2.status_code == 200, v2.text

    exported = client.get(f"/global/studio/news/scenarios/{scenario}/package")
    assert exported.status_code == 200, exported.text
    pkg = exported.json()
    assert pkg["format_version"] == 2
    assert pkg["background_story"] == "旧路由 v2 场景"
    cards = {c["local_id"]: c for c in pkg["cards"]}
    assert set(cards) == {root_id, child_id}  # direct cards keep their own id as local id
    root = cards[root_id]
    child = cards[child_id]
    assert root["tags"] == ["a", "b"]
    assert root["rarity"] == "EPIC"
    assert root["faction"] == "GOV"
    assert root["schedule"] == {"mode": "absolute", "at": "2026-12-20T09:00:00+00:00"}
    assert [(v["local_id"], v["parent_variant_local_id"], v["phase"]) for v in root["variants"]] == [
        (v1_id, None, "prewritten"),
        (v2.json()["variant_id"], v1_id, "prewritten"),
    ]
    assert {v["local_id"] for v in pkg["variants"]} == {v1_id, v2.json()["variant_id"]}
    assert child["parent_local_id"] == root_id
    assert child["success_criteria"]["world_v1"]["requires_broadcast_card"] == root_id
    assert child["activation_prob"] == 0.75
    chain = pkg["news_store_items"][0]["chain_tree"]
    assert [n["node_id"] for n in chain] == ["old_node_1", "old_node_2"]
    assert chain[1]["parent_node_id"] == "old_node_1"

    # Import into a copy scenario through the wired legacy route.
    copy = "scn:legacy-api-copy"
    imported = client.post(
        f"/global/studio/news/scenarios/{copy}/package",
        json={"actor_id": "author", "package": pkg},
    )
    assert imported.status_code == 200, imported.text
    meta = imported.json()
    assert meta["background_story"] == "旧路由 v2 场景"
    report = meta["import_report"]
    assert report["action"] == "created"
    mapped_root = report["mapping"]["cards"][root_id]
    mapped_child = report["mapping"]["cards"][child_id]
    assert mapped_root != root_id and mapped_child != child_id

    copy_cards = client.get(f"/global/studio/news/scenarios/{copy}/cards").json()
    assert {c["card_id"] for c in copy_cards} == {mapped_root, mapped_child}
    variants_resp = client.get(f"/global/studio/news/cards/{mapped_root}/variants")
    assert variants_resp.status_code == 200
    copy_variants = variants_resp.json()
    assert {v["variant_id"] for v in copy_variants} == {
        report["mapping"]["variants"][v1_id],
        report["mapping"]["variants"][v2.json()["variant_id"]],
    }
    assert any(v["parent_variant_id"] == report["mapping"]["variants"][v1_id] for v in copy_variants)

    # Same package again -> idempotent unchanged.
    again = client.post(
        f"/global/studio/news/scenarios/{copy}/package",
        json={"actor_id": "author", "package": pkg},
    )
    assert again.status_code == 200
    assert again.json()["import_report"]["action"] == "unchanged"

    # A room opened from the imported scenario instantiates only runtime cards;
    # prewritten variants stay candidates and the old-route events trigger.
    room = env.create_room(scenario_id=copy, epoch=EPOCH)
    env.initialize_room(room)
    imported_ids = env.query(
        room, "SELECT card_id, variant_id, text FROM news ORDER BY rowid"
    )
    assert all(r["variant_id"] is None for r in imported_ids)
    candidates = room_store.list_room_prewritten_variants(room)
    assert {c["variant_id"] for c in candidates} == {
        report["mapping"]["variants"][v1_id],
        report["mapping"]["variants"][v2.json()["variant_id"]],
    }
    assert {c["phase"] for c in candidates} == {"prewritten"}
    assert mapped_root in [r["card_id"] for r in imported_ids]

    assert set(pending_ids(env, room)) == {mapped_root, mapped_child}

    env.tick(room, datetime(2026, 12, 20, 9, 0, 1, tzinfo=timezone.utc))
    env.tick(room, datetime(2026, 12, 20, 9, 1, 1, tzinfo=timezone.utc))
    assert len(env.room_variants_for_text(room, "旧路由根卡")) == 1
    assert len(env.room_variants_for_text(room, "旧路由子卡")) == 1
    assert env.room_variants_for_text(room, "旧路由预写") == []
    # Candidates remain available (text candidates are not runtime versions).
    assert len(room_store.list_room_prewritten_variants(room)) == 2
