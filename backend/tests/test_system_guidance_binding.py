"""Binding/rollback invariants for trusted system-card guidance (设计 21 §十).

Guidance must bind to the exact runtime variant allocated inside the room
scenario tick, in the same transaction as the variant emit; replays are
idempotent and a failed registration cannot leave a variant without its
binding (nor a binding without its variant).
"""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _legacy_news_timing(monkeypatch):
    from news_time_legacy import pin_legacy

    pin_legacy(monkeypatch)

from market_reaction_support import (
    card,
    count,
    in_room,
    list_issuances,
    make_engine,
    make_runner,
    package,
    prepare_room,
    query,
    run_tick,
    setup_market,
    t,
    variant_for_card,
)
from world_template_support import world_env  # noqa: F401  (pytest fixture)

from ifrontier.infra.sqlite import news as news_db
from ifrontier.services import system_guidance as guidance_service


def _guidance() -> dict:
    return {
        "id": "binding-check",
        "targets": [
            {
                "role": "retail",
                "decision": "wrong_symbol",
                "target_symbol": "BBB",
                "size_multiplier": 1.2,
                "ttl_seconds": 300,
            }
        ],
    }


def test_guidance_registration_rolls_back_with_variant_emit_and_is_idempotent(
    world_env, monkeypatch
) -> None:
    pkg = package(
        [
            card(
                "notice",
                text="AAA 工厂发生事故，生产线停产。",
                symbols=["AAA"],
                guidance=_guidance(),
                schedule_offset=10,
            )
        ]
    )
    room, card_map = prepare_room(world_env, pkg, label="binding")
    setup_market(room)
    card_id = card_map["notice"]
    _store, _news, engine = make_engine(runner=make_runner([])[2])

    def _boom(**_kwargs):
        raise RuntimeError("simulated guidance binding failure")

    # 1) Failure while binding guidance must roll the runtime variant/event back
    #    and release the claimed scenario card for a clean retry.
    with monkeypatch.context() as patch:
        patch.setattr(
            "ifrontier.services.system_guidance.register_issued_guidance", _boom
        )
        with pytest.raises(RuntimeError, match="simulated guidance binding failure"):
            run_tick(engine, room, t(10))

    assert count(
        room,
        "SELECT COUNT(*) FROM news WHERE card_id = ? AND variant_id IS NOT NULL",
        (card_id,),
    ) == 0
    assert count(
        room,
        "SELECT COUNT(*) FROM events WHERE event_type IN "
        "('news.variant_emitted', 'EventType.NEWS_VARIANT_EMITTED')",
    ) == 0
    assert list_issuances(room) == []
    main_row = query(
        room,
        "SELECT activated_at, scenario_outcome FROM news WHERE card_id = ? AND variant_id IS NULL",
        (card_id,),
    )
    assert main_row and main_row[0]["activated_at"] is None
    assert main_row[0]["scenario_outcome"] is None

    # 2) The retry commits variant + guidance + audit event together.
    run_tick(engine, room, t(10))
    variant_id = variant_for_card(room, card_id)
    issuances = list_issuances(room, variant_id=variant_id)
    assert len(issuances) == 1
    assert issuances[0]["guidance_id"] == "binding-check"
    assert issuances[0]["card_id"] == card_id
    assert count(
        room,
        "SELECT COUNT(*) FROM events WHERE event_type = ?",
        (guidance_service.GUIDANCE_ISSUED_EVENT,),
    ) == 1

    # 3) Replaying registration for the same exact variant is idempotent: same
    #    issuance, no duplicate row, no duplicate audit event, no new privilege.
    with in_room(room):
        main_card = news_db.get_main_card(card_id)
        replay = guidance_service.register_issued_guidance(
            card=main_card, variant_id=variant_id, issued_at=t(10)
        )
    assert [row["issuance_id"] for row in replay] == [issuances[0]["issuance_id"]]
    assert len(list_issuances(room, variant_id=variant_id)) == 1
    assert count(
        room,
        "SELECT COUNT(*) FROM events WHERE event_type = ?",
        (guidance_service.GUIDANCE_ISSUED_EVENT,),
    ) == 1


def test_player_derived_or_copied_versions_cannot_register_guidance(world_env) -> None:
    pkg = package(
        [
            card(
                "notice",
                text="AAA 工厂发生事故，生产线停产。",
                symbols=["AAA"],
                guidance=_guidance(),
                schedule_offset=10,
            )
        ]
    )
    room, card_map = prepare_room(world_env, pkg, label="binding-derived")
    setup_market(room)
    card_id = card_map["notice"]
    _store, news, engine = make_engine(runner=make_runner([])[2])
    run_tick(engine, room, t(10))
    variant_id = variant_for_card(room, card_id)

    with in_room(room):
        main_card = news_db.get_main_card(card_id)
        child_variant, _ = news.mutate_variant(
            parent_variant_id=variant_id,
            editor_id="user:alice",
            new_text="AAA 工厂发生事故，生产线停产！",
            now=t(20),
        )
        assert guidance_service.register_issued_guidance(
            card=main_card, variant_id=child_variant, issued_at=t(20)
        ) == []
        # A hand-copied player card with the same words is not the frozen
        # scenario card, even when it carries a similar guidance payload.
        copy_card_id, _ = news.create_card(
            kind="MAJOR_EVENT",
            image_anchor_id=None,
            image_uri=None,
            truth_payload={"kind": "MAJOR_EVENT"},
            symbols=["AAA"],
            tags=["scenario"],
            actor_id="system",
            success_criteria={"system_guidance": _guidance()},
            scenario_id="scenario:copied",
            scheduled_at=t(30).isoformat(),
            now=t(25),
        )
        copy_variant, _ = news.emit_variant(
            card_id=copy_card_id,
            author_id="system",
            text="AAA 工厂发生事故，生产线停产。",
            now=t(26),
        )
        copy_card = news_db.get_main_card(copy_card_id)
        assert guidance_service.register_issued_guidance(
            card=copy_card, variant_id=copy_variant, issued_at=t(26)
        ) == []

    assert list_issuances(room, variant_id=child_variant) == []
    assert list_issuances(room, variant_id=copy_variant) == []
    # The trusted original binding is untouched by derived/copied versions.
    assert [
        row["issuance_id"] for row in list_issuances(room, variant_id=variant_id)
    ] == [row["issuance_id"] for row in list_issuances(room, card_id=card_id)]
