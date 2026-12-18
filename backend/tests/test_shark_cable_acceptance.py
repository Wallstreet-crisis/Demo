"""Design 22 scenario E: cable outage, shark rewrite and counter-evidence.

The real construction outage is recorded as a world fact and a private
delivery plan.  The repair crew receives the work order first, residents get
a partial notice, a resident rewrites that notice into a "shark bit the
cable" story, the rewrite is forwarded to one other player, an independent
inspection report is delivered to the residents, and only then is the
official public notice broadcast.  Actual history, original report, rewrite,
forward, counter-evidence and the evidence pack remain distinct; no market
reaction or trade impact is simulated here.
"""
from __future__ import annotations

from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.infra.sqlite.ledger import create_account
from ifrontier.services import scenario_rules, world_facts
from ifrontier.services.news_delivery import (
    get_plan_timeline,
    observer_can_read_variant,
)
from ifrontier.services.news_evidence import NewsEvidenceService
from ifrontier.services.news_intelligence import (
    NewsIntelligenceEngine,
    build_reader_view,
)
from ifrontier.services.news_mutation import mutate_variant_charged
from world_plot_delivery_support import (
    activity_snapshot,
    broadcasts,
    company_state,
    count,
    feed_texts,
    isolated_room,
    make_card,
    make_engine,
    record_fact,
    t,
    tick,
    variant_texts,
)

W_TEXT = (
    "Work order: contractor cut the east branch cable at Harbor 7; "
    "repair crew dispatched, ETA 40 minutes."
)
R_TEXT = (
    "Residents near Harbor 7 report an internet outage; partial notice: "
    "east branch affected, repair underway."
)
P_TEXT = (
    "Public notice: east branch cable damaged at Harbor 7; repair ETA 40 "
    "minutes; main trunks intact."
)
SHARK_TEXT = (
    "Shark bit the east branch cable at Harbor 7; repair underway."
)
INSPECTION_TEXT = (
    "Independent cable inspection: cut marks match mechanical excavation; "
    "no shark bite evidence found at Harbor 7."
)


def _variant_of(card_id: str) -> str:
    rows = get_connection().execute(
        "SELECT variant_id FROM news WHERE card_id = ? AND variant_id IS NOT NULL "
        "ORDER BY rowid ASC",
        (card_id,),
    ).fetchall()
    assert rows, f"no runtime variant for {card_id}"
    return str(rows[0]["variant_id"])


def _inbox_variants(user_id: str) -> set[str]:
    return {str(row["variant_id"]) for row in news_db.list_inbox(user_id, limit=100)}


def test_shark_cable_fact_rewrite_forward_counter_and_public_notice_stay_distinct(
    tmp_path, monkeypatch
) -> None:
    with isolated_room(tmp_path, monkeypatch, "shark-cable") as _room:
        # Billing rates are operator-configurable.  This scenario uses a
        # small linear rate so the rewrite cost is readable in the record;
        # exponential growth and cumulative rounding are covered by
        # ``test_news_mutation_billing.py``.
        monkeypatch.setenv("IF_NEWS_MUTATION_FIRST_CHAR_CASH", "0.05")
        monkeypatch.setenv("IF_NEWS_MUTATION_GROWTH_RATIO", "1.0")
        # Alice pays for her rewrite from a normal player account.  This is
        # the only ledger effect in this scenario; no trade/market reaction is
        # invented for the shark rumour.
        create_account("user:alice", owner_type="user", initial_cash=100_000.0)
        store, news, engine = make_engine()
        facts = world_facts.WorldFactsService(event_store=store, news_service=news)
        record_fact(
            facts,
            "world:harbor:outage",
            occurred_at=t(10),
            now=t(11),
            kind="OUTAGE",
            subject="port:harbor-7",
            scope=["port:harbor-7", "company:AAA"],
            attributes={
                "cause": "construction",
                "site": "Harbor 7 east branch",
                "reported_by": "maintenance",
            },
        )
        world_v1 = {
            "world_fact": {
                "fact_key": "world:harbor:outage",
                "status": ["OCCURRED"],
            }
        }
        plan_id = "plan:harbor-7-outage"
        make_card(
            "scn:harbor:work-order",
            scheduled_at=t(100),
            kind="RUMOR",
            text=W_TEXT,
            symbols=["AAA"],
            world_v1=world_v1,
            delivery_plan={
                "plan_id": plan_id,
                "story_key": "harbor-7-outage",
                "steps": [
                    {
                        "step_id": "work-order-to-repair",
                        "version": "success",
                        "channel": "private",
                        "targets": {
                            "candidates": [
                                {
                                    "source": "users",
                                    "ids": ["user:maint-1", "user:maint-2"],
                                }
                            ],
                            "quota": 3,
                            "exclude": ["user:dispatcher", "user:insurer"],
                            "fallback": {"candidates": [{"source": "any_user"}]},
                            "seed": "work-order",
                        },
                        "delivery_reason": "INTELLIGENCE:work-order",
                        "delay_seconds": 0,
                        "effective_delay_seconds": 0,
                    },
                    {
                        "step_id": "residents-partial",
                        "source_card_local_id": "scn:harbor:residents",
                        "version": "success",
                        "channel": "private",
                        "targets": {
                            "candidates": [
                                {
                                    "source": "users",
                                    "ids": ["user:alice", "user:bob"],
                                }
                            ],
                            "quota": 2,
                            "seed": "residents",
                        },
                        "delivery_reason": "INTELLIGENCE:residents-partial",
                        "delay_seconds": 60,
                        "effective_delay_seconds": 30,
                        "depends_on": ["work-order-to-repair"],
                    },
                    {
                        "step_id": "public-notice",
                        "source_card_local_id": "scn:harbor:public",
                        "version": "success",
                        "channel": "broadcast",
                        "delay_seconds": 240,
                        "depends_on": ["work-order-to-repair"],
                    },
                ],
            },
        )
        make_card(
            "scn:harbor:residents",
            scheduled_at=t(100),
            kind="RUMOR",
            text=R_TEXT,
            symbols=["AAA"],
            world_v1=world_v1,
        )
        make_card(
            "scn:harbor:public",
            scheduled_at=t(100),
            kind="WORLD_EVENT",
            text=P_TEXT,
            symbols=["AAA"],
            world_v1=world_v1,
        )
        fact_rows_before = count("SELECT COUNT(*) FROM world_fact_records")
        company_before = company_state()

        # T=100: repair crew gets the work order; T=160: residents get the
        # partial notice.  The public notice is not out yet.
        tick(engine, t(100))
        tick(engine, t(160))
        work_variant = _variant_of("scn:harbor:work-order")
        residents_variant = _variant_of("scn:harbor:residents")
        public_variant = _variant_of("scn:harbor:public")
        initial_timeline = get_plan_timeline(plan_id)
        wo_step = next(
            s for s in initial_timeline["steps"] if s["step_id"] == "work-order-to-repair"
        )
        wo_recipients = {r["user_id"] for r in wo_step["receipts"]}
        assert {"user:maint-1", "user:maint-2"} <= wo_recipients
        ordinary = wo_recipients - {"user:maint-1", "user:maint-2"}
        assert len(ordinary) == 1 and ordinary <= {
            "user:alice",
            "user:bob",
            "user:carol",
        }
        ordinary_user = next(iter(ordinary))
        assert _inbox_variants("user:maint-1") == {work_variant}
        for resident in ("user:alice", "user:bob"):
            expected = {residents_variant}
            if resident == ordinary_user:
                expected.add(work_variant)
            assert _inbox_variants(resident) == expected
        assert _inbox_variants("user:dispatcher") == set()
        assert broadcasts(public_variant) == []
        assert feed_texts() == []

        # T=200: Alice rewrites the partial notice as "shark bit the cable".
        # The server measures the visible diff and charges Alice; the parent
        # text, original delivery and world fact are unchanged.
        outcome = mutate_variant_charged(
            news,
            parent_variant_id=residents_variant,
            editor_id="user:alice",
            new_text=SHARK_TEXT,
            max_spend_cash=50_000.0,
            visible_claim={
                "direction": "DOWN",
                "impact_map": {"AAA": "DOWN"},
                "claim_text": "鲨鱼咬断光缆，抢修中",
                "subject": "port:harbor-7",
            },
            now=t(200),
        )
        shark_variant = outcome.new_variant_id
        assert outcome.depth == 1
        assert outcome.edit_units > 0
        assert outcome.cost_cash > 0
        assert SHARK_TEXT in {
            row["text"] for row in variant_texts("scn:harbor:residents")
        }
        assert residents_variant in _inbox_variants("user:alice")
        assert shark_variant not in _inbox_variants("user:alice")
        assert shark_variant not in _inbox_variants("user:bob")
        assert broadcasts(shark_variant) == []
        assert feed_texts() == []  # rewriting never auto-broadcasts

        # T=205: Alice forwards her rewrite only to Carol (one recipient).
        news.deliver_variant(
            variant_id=shark_variant,
            to_player_id="user:carol",
            from_actor_id="user:alice",
            visibility_level="NORMAL",
            delivery_reason="FORWARD",
            now=t(205),
        )
        assert shark_variant in _inbox_variants("user:carol")
        assert residents_variant not in _inbox_variants("user:carol")
        assert shark_variant not in _inbox_variants("user:bob")

        # T=210: an independent inspection report reaches Alice and Bob as a
        # counter-evidence card from a different root source.
        make_card(
            "scn:harbor:inspection",
            scheduled_at=t(1000),  # not an auto-tick card; emitted explicitly below
            kind="RUMOR",
            text=INSPECTION_TEXT,
            symbols=["AAA"],
            tags=["independent", "inspection"],
        )
        inspection_variant, _ = news.emit_variant(
            card_id="scn:harbor:inspection",
            author_id="user:inspector",
            text=INSPECTION_TEXT,
            now=t(210),
        )
        for recipient in ("user:alice", "user:bob"):
            news.deliver_variant(
                variant_id=inspection_variant,
                to_player_id=recipient,
                from_actor_id="user:inspector",
                visibility_level="NORMAL",
                delivery_reason="INDEPENDENT_INSPECTION",
                now=t(210),
            )
        assert inspection_variant in _inbox_variants("user:alice")
        assert inspection_variant in _inbox_variants("user:bob")
        assert inspection_variant not in _inbox_variants("user:carol")

        # T=340: the plan broadcasts the original public notice once.  The
        # rewrite and the inspection never enter the public feed.
        tick(engine, t(340))
        assert feed_texts() == [P_TEXT]
        assert len(broadcasts(public_variant)) == 1
        assert broadcasts(shark_variant) == []
        assert broadcasts(inspection_variant) == []
        timeline = get_plan_timeline(plan_id)
        assert timeline["status"] == "COMPLETED"
        assert {s["step_id"] for s in timeline["steps"]} == {
            "work-order-to-repair",
            "residents-partial",
            "public-notice",
        }
        assert observer_can_read_variant("user:carol", shark_variant) is True
        assert observer_can_read_variant("user:bob", shark_variant) is False
        assert observer_can_read_variant("user:dispatcher", work_variant) is False

        # Actual history remains the recorded construction outage fact; the
        # shark story and inspection never rewrite world facts or company
        # state, and the public notice does not mutate them either.
        fact_row = dict(
            get_connection()
            .execute(
                "SELECT * FROM world_fact_records WHERE fact_key = ?",
                ("world:harbor:outage",),
            )
            .fetchone()
        )
        attributes_json = str(fact_row.get("attributes_json") or "")
        assert "construction" in attributes_json
        assert count("SELECT COUNT(*) FROM world_fact_records") == fact_rows_before
        assert facts.get_fact_state(
            "world:harbor:outage", as_of=t(341), audience="internal"
        ) == "UNDISCLOSED"
        assert company_state() == company_before

        # Readers only get visible material: the rewrite's visible claim and
        # text feed the reader view; hidden truth/risk fields are absent.
        context = news.get_variant_context(variant_id=shark_variant)
        assert "truth_payload_json" not in context and "truth_payload" not in context
        view = build_reader_view(variant_id=shark_variant, ctx=context)
        signal = NewsIntelligenceEngine().build_reader_signal(view, now=t(220))
        assert signal.source_group == "scn:harbor:residents"
        assert signal.direction_map.get("AAA", 0.0) < 0
        assert signal.visible_claim_text == "鲨鱼咬断光缆，抢修中"
        assert "shark" in view.robot_news_text().lower()

        # Investigation/evidence: Alice can build an evidence pack from both
        # the original partial notice and the independent inspection report.
        evidence = NewsEvidenceService(event_store=store)
        pack = evidence.build_pack(
            "user:alice",
            items=[
                {"variant_id": residents_variant, "label": "residents partial notice"},
                {"variant_id": inspection_variant, "label": "independent inspection"},
            ],
            purpose="DISPUTE",
            title="Harbor 7 cable outage investigation",
        )
        assert pack["ok"] is True
        assert len(pack["items"]) == 2
        assert pack["dedupe"]["unique_source_groups"] == 2
        pack_id = pack["pack"]["pack_id"]
        owned = evidence.get_pack(pack_id, observer_id="user:alice")
        assert owned.get("ok") is True
        stranger = evidence.get_pack(pack_id, observer_id="user:bob")
        assert stranger.get("ok") is not True

        # Only Alice's rewrite was charged; no trade, order, contract or
        # market reaction was fabricated for the shark story.
        assert count("SELECT COUNT(*) FROM market_trades WHERE symbol = 'AAA'") == 0
        assert count("SELECT COUNT(*) FROM orders WHERE account_id = 'user:alice'") == 0
