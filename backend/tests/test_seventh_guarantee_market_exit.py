"""P6 experiment 2 — evidence market and exit/recovery branches (《第七份担保》).

Second half of the seventh-guarantee scenario: same-source retellings vs
independent evidence, a false statement kept as "was stated", exclusive and
confidential information sales, partial public disclosure/broadcast, and the
service-exit / adapter-failure / restart / idempotency branch.  All state is
produced by real services over isolated SQLite rooms.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from attestation_fixture import SpyAdapter, env  # noqa: E402,F401

from credit_history_fixture import T6, assert_no_scoring, blob, query, records_of  # noqa: E402
from seventh_guarantee_fixture import *  # noqa: E402,F401,F403

from ifrontier.infra.sqlite.db import close_connection, get_connection  # noqa: E402
from ifrontier.infra.sqlite.event_store import SqliteEventStore  # noqa: E402
from ifrontier.services.attestation_registry import (  # noqa: E402
    CHALLENGE_OPEN,
    CHALLENGE_OVERTURNED,
    CHALLENGE_UNDER_REVIEW,
    CONCLUSION_DEFAULT_PASS,
    CONCLUSION_FOUND,
    CONCLUSION_INCOMPLETE,
    ChallengeUnavailableError,
    ServiceUnavailableError,
)
from ifrontier.services.contracts import ContractService  # noqa: E402


def _ledger_net() -> float:
    return round(
        float(get_connection().execute("SELECT COALESCE(SUM(delta), 0) AS s FROM ledger_entries").fetchone()["s"]),
        6,
    )


def _event_type_count(*aliases: str) -> int:
    marks = ",".join("?" for _ in aliases)
    return int(
        get_connection()
        .execute(f"SELECT COUNT(*) AS n FROM events WHERE event_type IN ({marks})", aliases)
        .fetchone()["n"]
    )


def _assert_conservation(w, *, expected_total: float = OPENING_CASH * 15) -> None:
    assert scenario_cash_total() == expected_total
    assert scenario_cash_total() == w["total_at_open"]
    assert seeded_side_cash() == w["seeded_cash"]
    assert _ledger_net() == 0.0
    rows = cash_rows()
    assert all(float(value) >= 0.0 for value in rows.values()), rows
    for account_id, value in rows.items():
        if account_id.startswith("attestation:case:") and account_id.endswith(":escrow"):
            assert value == 0.0, (account_id, value)


# ===========================================================================
# 3. Evidence packs and the information market
# ===========================================================================


def test_evidence_pack_same_source_false_statement_and_information_market(env):
    w = build_seven_guarantee_world(env, variant="mixed")
    svc = w["svc"]
    evidence = w["evidence"]
    news = w["news"]
    library = w["library"]
    deals = w["deals"]
    submissions = w["submissions"]
    pack_prior = library["pack_prior"]
    pack_seventh = library["pack_seventh"]
    pack_public = library["pack_public"]
    prior_id = pack_prior["pack"]["pack_id"]
    seventh_id = pack_seventh["pack"]["pack_id"]
    public_id = pack_public["pack"]["pack_id"]

    # --- same-source retellings are one group, not independent evidence ------
    assert pack_prior["pack"]["item_count"] == 8
    assert pack_prior["dedupe"] == {
        "total_items": 8,
        "unique_source_groups": 6,
        "duplicate_items": 2,
        "independent_group_count": 6,
    }
    v_orig_item = find_item(pack_prior, version_id=library["v_orig"])
    v_retell_item = find_item(pack_prior, version_id=library["v_retell"])
    v_indep_item = find_item(pack_prior, version_id=library["v_indep"])
    false_item = find_item(pack_prior, version_id=library["false_msg_id"])
    assert v_orig_item["source_group"] == v_retell_item["source_group"]
    assert v_indep_item["source_group"] != v_orig_item["source_group"]
    assert v_retell_item["snapshot"]["version_relation"] == "retelling"
    assert v_retell_item["snapshot"]["parent_variant_id"] == library["v_orig"]
    # the borrower's false statement is a cited chat statement, never a fact
    assert false_item["kind"] == "chat_message"
    assert false_item["assertion_only"] is True
    assert false_item["source_group"] == "author:user:borrower_d"
    assert "已按期足额偿还" in blob(false_item)
    # B's own declarations/draft share one author group and are assertion-only
    d_prior_item = find_item(pack_prior, version_id=library["declarations"]["b_prior"])
    d_draft_item = find_item(pack_prior, version_id=library["declarations"]["b_draft"])
    assert d_prior_item["source_group"] == d_draft_item["source_group"] == "author:user:b"
    assert d_prior_item["assertion_only"] is True and d_draft_item["draft"] is True
    assert d_draft_item["sharing"] == "WITHHOLD"
    # Pack-owner trace: no fact established; statements stay assertions.
    trace = evidence.trace_pack(prior_id, INVESTIGATOR)
    assert trace["ok"] is True
    assert trace["facts_established"] == []
    assert trace["truth_status"] == "NOT_ADJUDICATED"
    assert trace["corroboration"]["independent_group_count"] == 6
    assert trace["corroboration"]["same_source_item_count"] == 2
    assertions = list(trace["assertions"])
    false_assertion = next(a for a in assertions if "已按期足额偿还" in str(a.get("text") or ""))
    assert false_assertion["assertion_only"] is True
    assert false_assertion["adjudicated"] is False
    assert false_assertion["kind"] == "chat_message"
    assert set(trace["assertion_only_item_ids"]) >= {
        false_item["item_id"],
        d_prior_item["item_id"],
        d_draft_item["item_id"],
        find_item(pack_prior, version_id=library["msg_id"])["item_id"],
    }
    # No fact tables were written by declaration/pack/trace.
    assert table_count("company_facts") == 0
    assert table_count("world_fact_records") == 0
    assert _event_type_count("news.broadcasted", "EventType.NEWS_BROADCASTED") == 1  # only B's later brief

    # --- submission to B5/B6: case manifest dedupe, drafts and reviewer scope -
    sub_b5 = submissions["b5"]
    assert sub_b5["ok"] is True and sub_b5["status"] == "OK" and sub_b5["idempotent"] is False
    assert sub_b5["audience_counts"] == {"CASE": 6, "REVIEWER_ONLY": 1, "SERVICE_ONLY": 0, "PRIVATE": 0}
    assert sub_b5["withheld_item_ids"] == [d_draft_item["item_id"]]
    assert submissions["b5_replay"]["ok"] is True and submissions["b5_replay"]["idempotent"] is True
    assert submissions["b5_replay"]["submission_id"] == sub_b5["submission_id"]
    map_b5 = sub_b5["item_material_map"]
    assert d_draft_item["item_id"] not in map_b5
    reviewer_msg_item = find_item(pack_prior, version_id=library["msg_id"])
    assert reviewer_msg_item["item_id"] in map_b5
    assert set(sub_b5["manifests"]) == {"CASE", "REVIEWER"}
    case_manifest = svc.get_material(INVESTIGATOR, sub_b5["manifests"]["CASE"]["material_id"], as_of=None)
    case_content = case_manifest["content"]
    assert case_content["schema"] == "news_evidence.manifest.v1"
    assert case_content["audience"] == "CASE"
    assert case_content["item_count"] == 6
    assert case_content["facts_established"] == []
    assert case_content["dedupe"] == {
        "total_items": 6,
        "unique_source_groups": 5,
        "duplicate_items": 1,
        "independent_group_count": 5,
    }
    case_manifest_item_ids = {i["item_id"] for i in case_content["items"]}
    assert reviewer_msg_item["item_id"] not in case_manifest_item_ids
    assert d_draft_item["item_id"] not in case_manifest_item_ids
    rv_manifest = svc.get_material(INVESTIGATOR, sub_b5["manifests"]["REVIEWER"]["material_id"], as_of=None)
    rv_content = rv_manifest["content"]
    assert rv_content["audience"] == "REVIEWER" and rv_content["item_count"] == 7
    rv_manifest_item_ids = {i["item_id"] for i in rv_content["items"]}
    assert reviewer_msg_item["item_id"] in rv_manifest_item_ids
    assert d_draft_item["item_id"] not in rv_manifest_item_ids
    assert rv_content["dedupe"] == {
        "total_items": 7,
        "unique_source_groups": 6,
        "duplicate_items": 1,
        "independent_group_count": 6,
    }
    assert submissions["b6"]["ok"] is True and submissions["b6"]["submission_id"] != sub_b5["submission_id"]

    # C (issuing service) reads case materials, never the reviewer-only source
    # or the draft; D (independent reviewer) may read the protected source.
    c_mats = svc.list_materials(OPERATOR_ID, w["cases"]["B5"], include_content=True)
    c_blob = blob(c_mats)
    c_mat_ids = {m["material_id"] for m in c_mats}
    assert "已按期足额偿还" in c_blob  # the false statement is visible as a statement
    assert "内部确认" not in c_blob
    assert "内部工作假设" not in c_blob
    assert map_b5[reviewer_msg_item["item_id"]] not in c_mat_ids
    d_mats = svc.list_materials("registry:review", w["cases"]["B5"], include_content=True)
    d_blob = blob(d_mats)
    d_mat_ids = {m["material_id"] for m in d_mats}
    assert "内部确认" in d_blob  # reviewer-only identity source
    assert "内部工作假设" not in d_blob
    assert map_b5[reviewer_msg_item["item_id"]] in d_mat_ids
    assert d_draft_item["item_id"] not in map_b5
    # The challenge ruling is decided by positive-signal materials, not by the
    # false declaration (the false chat item is not in the ruling's evidence refs).
    b5_claim = svc.get_claim(OPERATOR_ID, w["claims"]["B5"])
    assert b5_claim["basis"]["signals"] == ["violation"]
    false_material_id = map_b5[false_item["item_id"]]
    assert false_material_id not in b5_claim["evidence_refs"]
    assert b5_claim["evidence_refs"], "ruling should cite the positive-signal materials"
    for ref in b5_claim["evidence_refs"]:
        assert ref in {map_b5[i] for i in (v_orig_item["item_id"], v_retell_item["item_id"], v_indep_item["item_id"])}

    # --- investor buys exclusive READERS access: real payment + scoped grant -
    assert deals["investor_grant"]["ok"] is True
    assert deals["investor_grant_replay"]["ok"] is True
    assert deals["investor_grant_replay"]["idempotent"] is True
    assert deals["investor_grant_replay"]["disclosure"]["disclosure_id"] == deals["investor_grant"]["disclosure"]["disclosure_id"]
    disclosed_investor = set(deals["investor_grant"]["disclosed_item_ids"])
    assert len(disclosed_investor) == 4
    hidden_investor = set(deals["investor_grant"]["hidden_item_ids"])
    assert len(hidden_investor) == 4
    # Hidden set: the retainer receipt, B's judgment, B's draft and the reviewer-only msg.
    assert hidden_investor == {
        find_item(pack_prior, version_id=library["retainer_event_id"])["item_id"],
        find_item(pack_prior, version_id=library["declarations"]["b_prior"])["item_id"],
        find_item(pack_prior, version_id=library["declarations"]["b_draft"])["item_id"],
        find_item(pack_prior, version_id=library["msg_id"])["item_id"],
    }
    inv_pack = evidence.get_pack(prior_id, INVESTOR)
    assert inv_pack["ok"] is True and inv_pack["view"] == "DISCLOSED_PARTIAL"
    inv_ids = {i["item_id"] for i in inv_pack["items"]}
    assert inv_ids == disclosed_investor
    inv_blob = blob(inv_pack)
    assert deals["prior_items"]["false_msg"] in inv_ids  # false chat statement licensed to investor
    assert "已按期足额偿还" in inv_blob
    assert "内部工作假设" not in inv_blob
    assert "内部确认" not in inv_blob
    assert "担保追偿调查服务" not in inv_blob  # B's retainer receipt is not part of the licence
    assert "调查判断" not in inv_blob  # B's own judgment stays with B
    for outsider in (MALLORY, OPERATOR_ID, "public"):
        denied = evidence.get_pack(prior_id, outsider)
        assert denied["ok"] is False and denied["status"] == "UNAUTHORIZED"
        assert "已按期足额偿还" not in blob(denied)
        assert "培训报名表" not in blob(denied) and "资金" not in blob(denied)

    # --- guarantor pays for a confidential investigation report --------------
    assert deals["guarantor_grant"]["ok"] is True
    gu_hidden = set(deals["guarantor_grant"]["hidden_item_ids"])
    assert len(deals["guarantor_grant"]["disclosed_item_ids"]) == 2
    assert gu_hidden == {
        find_item(pack_seventh, version_id=library["retainer_event_id"])["item_id"]
    }
    gu_pack = evidence.get_pack(seventh_id, OPERATOR_ID)
    assert gu_pack["ok"] is True and gu_pack["view"] == "DISCLOSED_PARTIAL"
    gu_ids = {i["item_id"] for i in gu_pack["items"]}
    assert gu_ids == set(deals["guarantor_grant"]["disclosed_item_ids"])
    gu_blob = blob(gu_pack)
    assert "资金转付关联供应商" in gu_blob
    assert "已按期足额偿还" in gu_blob
    assert "担保追偿调查服务" not in gu_blob
    for outsider in (MALLORY, INVESTOR, "public"):
        denied = evidence.get_pack(seventh_id, outsider)
        assert denied["ok"] is False and denied["status"] == "UNAUTHORIZED"
        assert "资金转付关联供应商" not in blob(denied)
    # The guarantee institution's own contract/payment is real and leaves a
    # ledger trail; confidentiality is contractual, not a hidden public fact.
    assert cash(OPERATOR_ID) == 83_500.0
    assert cash(INVESTIGATOR) == 102_900.0
    assert cash(INVESTOR) == 98_800.0
    assert contract_status(w["contracts"], deals["guarantor_contract_id"]) == "SETTLED"
    assert contract_status(w["contracts"], deals["investor_contract_id"]) == "SETTLED"

    # --- B publishes only a part; drafts / unrelated / private sources stay in
    assert deals["denied_public"]["ok"] is False and deals["denied_public"]["status"] == "UNAUTHORIZED"
    assert deals["public_grant"]["ok"] is True and deals["public_grant"]["disclosed_item_ids"]
    assert len(deals["public_grant"]["disclosed_item_ids"]) == 2
    assert len(deals["public_grant"]["hidden_item_ids"]) == 3
    assert deals["public_grant_replay"]["idempotent"] is True
    pub_pack = evidence.get_pack(public_id, "public")
    assert pub_pack["ok"] is True and pub_pack["view"] == "DISCLOSED_PARTIAL"
    pub_ids = {i["item_id"] for i in pub_pack["items"]}
    assert pub_ids == set(deals["public_grant"]["disclosed_item_ids"])
    pub_blob = blob(pub_pack)
    assert "公开简报" in pub_blob and "公开说明" in pub_blob
    for leaked in ("内部工作假设", "泊位租赁", "到期未还，借款方已将贷款资金转出", "内部确认"):
        assert leaked not in pub_blob, leaked
    assert pub_pack["facts_established"] == []
    # Any stranger sees the same two public items, never more.
    for stranger in (MALLORY, INVESTOR, OPERATOR_ID, BANK):
        other = evidence.get_pack(public_id, stranger)
        assert other["ok"] is True and {i["item_id"] for i in other["items"]} == pub_ids
        assert blob(other) == blob(pub_pack)
    # Owner B still has the whole pack (5 items), including drafts.
    owner_pub = evidence.get_pack(public_id, INVESTIGATOR)
    assert owner_pub["ok"] is True and owner_pub["view"] == "OWNER"
    assert len(owner_pub["items"]) == 5
    assert any(i["draft"] for i in owner_pub["items"])
    assert public_id not in (prior_id, seventh_id)

    # --- paid confidentiality does not auto-publish, but is not tech-enforced -
    owner_seventh = evidence.get_pack(seventh_id, INVESTIGATOR)
    conf_item = find_item(owner_seventh, version_id=library["v_enterprise"])
    assert conf_item["permissions"]["public_disclosure"] is True  # contractual limit, not a lock
    assert evidence.get_pack(seventh_id, "public")["ok"] is False  # not public by default
    assert evidence.get_pack(prior_id, "public")["ok"] is False

    # --- ownership did not transfer automatically; no broadcast of private data
    assert news.list_owned_cards(user_id=INVESTOR, limit=200) == []
    owned_b = set(news.list_owned_cards(user_id=INVESTIGATOR, limit=200))
    assert owned_b == {library["card_enterprise"], library["card_brief"], library["card_unrelated"]}
    owner_rows = get_connection().execute(
        "SELECT user_id, COUNT(*) AS n FROM news_ownership GROUP BY user_id"
    ).fetchall()
    assert {str(r["user_id"]): int(r["n"]) for r in owner_rows} == {INVESTIGATOR: 3}
    # Public news broadcast exists only for the sanitised brief, delivered to
    # every news user, and replays idempotently under the same correlation id.
    broadcast = deals["broadcast"]
    assert broadcast["delivered"] == 6
    assert broadcast["replayed"] is False
    assert broadcast["delivered_replay"] == 6
    assert broadcast["replayed_again"] is True
    assert _event_type_count("news.broadcasted", "EventType.NEWS_BROADCASTED") == 1
    mallory_inbox = news.list_inbox(player_id=MALLORY, limit=100)
    investor_inbox = news.list_inbox(player_id=INVESTOR, limit=100)
    assert len(mallory_inbox) == 1 and len(investor_inbox) == 1
    assert library["v_owned"] in blob(mallory_inbox)
    for private_variant in (library["v_orig"], library["v_retell"], library["v_indep"], library["v_enterprise"]):
        assert private_variant not in blob(mallory_inbox)
        assert private_variant not in blob(investor_inbox)
    # Public news/evidence does not auto-correct the public credit record or
    # create a claim/fact; the three DEFAULT_PASS statements remain the record.
    pub_after = query("public", SERVICE_ID, as_of=T6, limit=500, attestation=svc)
    assert pub_after["coverage"]["visible_record_count"] == 3
    assert pub_after["summary"]["attestation"]["statements_by_conclusion"] == {"DEFAULT_PASS": 3}
    assert w["claims"]["B4"] not in blob(pub_after)
    assert w["claims"]["B7"] not in blob(pub_after)
    assert table_count("company_facts") == 0
    assert table_count("world_fact_records") == 0
    _assert_conservation(w)


# ===========================================================================
# 4. Service exit, adapter failure, restart, duplicate requests and idempotency
# ===========================================================================


def _exit_world(env):
    room = env.new_room(name="seventh-exit", seed=False)
    env.set_time("2026-12-17T09:00:00+00:00")
    seed_accounts(env)
    spy = SpyAdapter(fail_first=1)
    svc = env.service(adapters={"offline:deterministic": spy})
    contracts = ContractService(SqliteEventStore())
    register_guarantor(svc)
    settle_simple_contract(
        env,
        contracts,
        payer=OPERATOR_ID,
        payee=BOND_ACCOUNT,
        amount=10_000.0,
        at="2026-12-17T09:00:00+00:00",
        title="保证金注资（退出/故障测试）",
        payee_must_sign=False,
    )
    opened = {}
    for key, obs_end, window, limit in (
        ("X", "2026-12-17T09:10:00+00:00", 120, 2_000.0),
        ("Y", "2026-12-17T09:14:00+00:00", 60, 1_000.0),
        ("Z", "2026-12-17T09:20:00+00:00", 60, 1_000.0),
    ):
        opened[key] = open_guarantee_case(
            svc,
            request_key=f"exit-{key}",
            client_id=CREDITOR,
            subject_id=ENTERPRISE,
            object_ref=f"business:{key}",
            guarantee_limit=limit,
            open_at="2026-12-17T09:00:00+00:00",
            obs_end=obs_end,
            challenge_window_seconds=window,
            payout_amount=limit - 100.0,
            payout_to="CLIENT",
            eligible=("PARTIES",),
        )
    return {
        "room": room,
        "svc": svc,
        "spy": spy,
        "contracts": contracts,
        "opened": opened,
        "cases": {k: v["case_id"] for k, v in opened.items()},
    }


def test_service_exit_adapter_failure_restart_and_deposit_idempotency(env):
    world = _exit_world(env)
    room = world["room"]
    svc = world["svc"]
    spy = world["spy"]
    cases = world["cases"]

    # --- replay of accept_quote is idempotent (no second fee / reservation) --
    y_quote_id = world["opened"]["Y"]["quote_id"]
    before = (ledger_count(), event_count(), cash(CREDITOR), cash(BOND_ACCOUNT))
    accepted_again = svc.accept_quote(
        quote_id=y_quote_id, actor_id=CREDITOR, now="2026-12-17T09:00:00+00:00"
    )
    assert accepted_again["idempotent"] is True
    assert accepted_again["case_id"] == cases["Y"]
    assert (ledger_count(), event_count(), cash(CREDITOR), cash(BOND_ACCOUNT)) == before
    # Request replay with the same key returns the same quote, not a new order.
    replay_request = svc.request_quote(
        actor_id=CREDITOR,
        service_id=SERVICE_ID,
        request=guarantee_request(
            subject_id=ENTERPRISE,
            object_ref="business:Y",
            guarantee_limit=1_000.0,
            obs_end="2026-12-17T09:14:00+00:00",
            challenge_window_seconds=60,
            payout_amount=900.0,
            payout_to="CLIENT",
        ),
        request_key="exit-Y:request",
        now="2026-12-17T09:00:00+00:00",
    )
    assert replay_request["idempotent"] is True
    assert replay_request["quote_id"] == y_quote_id
    assert (ledger_count(), event_count(), cash(CREDITOR), cash(BOND_ACCOUNT)) == before

    # --- file challenge X (deposit 300), replay, and reject a second filing --
    env.set_time("2026-12-17T09:05:00+00:00")
    filed = svc.submit_challenge(
        case_id=cases["X"],
        challenger_id=CREDITOR,
        grounds="到期未还款",
        request_key="exit-x-challenge",
        materials=[
            {"title": "到期未还证据", "text": "到期日未收到还款", "content": {"signals": ["violation"]}}
        ],
        now="2026-12-17T09:05:00+00:00",
    )
    assert filed["status"] == CHALLENGE_OPEN and filed["deposit_paid"] is True
    ch_x = filed["challenge_id"]
    assert cash(CREDITOR) == 100_000.0 - 100.0 * 3 - 300.0
    assert cash(BOND_ACCOUNT) == 10_000.0
    replay = svc.submit_challenge(
        case_id=cases["X"],
        challenger_id=CREDITOR,
        grounds="到期未还款",
        request_key="exit-x-challenge",
        materials=[
            {"title": "到期未还证据", "text": "到期日未收到还款", "content": {"signals": ["violation"]}}
        ],
        now="2026-12-17T09:05:00+00:00",
    )
    assert replay["idempotent"] is True and replay["challenge_id"] == ch_x
    assert cash(CREDITOR) == 100_000.0 - 300.0 - 300.0  # still only one deposit
    with pytest.raises(ChallengeUnavailableError):
        svc.submit_challenge(
            case_id=cases["X"],
            challenger_id=CREDITOR,
            grounds="第二份重复挑战",
            request_key="exit-x-challenge-2",
            materials=[
                {"title": "重复", "text": "重复", "content": {"signals": ["violation"]}}
            ],
            now="2026-12-17T09:06:00+00:00",
        )
    assert cash(CREDITOR) == 100_000.0 - 300.0 - 300.0

    # --- adapter failure at deadline keeps the ruling pending, no money moves -
    ledger_before_fail = ledger_count()
    env.set_time("2026-12-17T09:12:00+00:00")
    first = svc.tick(now="2026-12-17T09:12:00+00:00")
    assert first["errors"] == []
    assert first["challenges_reviewed"] == []
    assert first["cases_closed"] == []
    assert svc.adapter_call_count() == 1
    pending = svc.get_challenge(OPERATOR_ID, ch_x)
    assert pending["status"] == CHALLENGE_UNDER_REVIEW
    assert pending["ruling"] is None and pending["final"] is False
    assert pending["deposit_status"] == "ESCROWED"
    assert ledger_count() == ledger_before_fail
    assert cash(BOND_ACCOUNT) == 10_000.0
    assert cash(REVIEWER_OPERATING) == 0.0
    assert cash(CREDITOR) == 100_000.0 - 300.0 - 300.0
    x_pending_pays = svc.list_payments(observer_id=OPERATOR_ID, case_id=cases["X"])
    assert {p["kind"] for p in x_pending_pays} == {"FEE_ESCROW", "CHALLENGE_DEPOSIT"}
    assert len(x_pending_pays) == 2

    # --- restart: reopen the room; the failed attempt is still recorded ------
    close_connection(room)
    svc2 = env.service(adapters={"offline:deterministic": spy})
    assert svc2.adapter_call_count() == 1
    calls = svc2.list_adapter_calls()
    assert [c["outcome"] for c in calls] == ["ERROR"]
    assert svc2.get_challenge(OPERATOR_ID, ch_x)["status"] == CHALLENGE_UNDER_REVIEW

    # retry tick at 09:13: review succeeds once, payout/fee/refund happen once,
    # and the no-objection case closes because its close time (09:12) passed.
    env.set_time("2026-12-17T09:13:00+00:00")
    second = svc2.tick(now="2026-12-17T09:13:00+00:00")
    assert second["errors"] == []
    assert len(second["challenges_reviewed"]) == 1
    assert second["challenges_reviewed"][0]["challenge_id"] == ch_x
    assert second["challenges_reviewed"][0]["ruling"] == CHALLENGE_OVERTURNED
    assert {c["case_id"] for c in second["cases_closed"]} == {cases["X"]}
    assert svc2.adapter_call_count() == 2
    assert [c["outcome"] for c in svc2.list_adapter_calls()] == ["ERROR", "OK"]
    resolved = svc2.get_challenge(OPERATOR_ID, ch_x)
    assert resolved["status"] == CHALLENGE_OVERTURNED and resolved["final"] is True
    assert resolved["deposit_status"] == "REFUNDED"
    assert resolved["ruling_detail"]["finance_settled"] is True
    assert resolved["ruling_detail"]["guarantee_consumed"] == 2_000.0
    assert resolved["ruling_detail"]["payout_amount"] == 1_900.0
    x_pays = {p["payment_key"]: p for p in svc2.list_payments(observer_id=OPERATOR_ID, case_id=cases["X"])}
    assert set(x_pays) == {
        f"case:{cases['X']}:fee_escrow",
        f"case:{cases['X']}:fee_release",
        f"challenge:{ch_x}:deposit",
        f"challenge:{ch_x}:deposit_refund",
        f"challenge:{ch_x}:review_fee_service",
        f"challenge:{ch_x}:guarantee_payout",
    }
    assert x_pays[f"challenge:{ch_x}:guarantee_payout"]["amount"] == 1_900.0
    assert cash(BOND_ACCOUNT) == 8_000.0
    assert cash(REVIEWER_OPERATING) == 100.0
    assert cash(OPERATING_ACCOUNT) == 100.0  # X fee released on review claim
    assert cash(CREDITOR) == 100_000.0 - 300.0 + 1_900.0  # fees 300 spent, deposit net 0, +1900 payout
    x_case = svc2.get_case(OPERATOR_ID, cases["X"])
    assert x_case["status"] == "CLOSED"
    assert x_case["guarantee_reserved"] == 0.0
    x_claims = svc2.list_claims(OPERATOR_ID, cases["X"])
    assert len(x_claims) == 1 and x_claims[0]["conclusion"] == CONCLUSION_FOUND

    # Replaying the tick never re-runs the review, re-pays or moves money.
    led = ledger_count()
    replay_tick = svc2.tick(now="2026-12-17T09:13:00+00:00")
    assert replay_tick["adapter_calls"] == 0
    assert replay_tick["challenges_reviewed"] == [] and replay_tick["cases_closed"] == []
    assert ledger_count() == led
    assert cash(BOND_ACCOUNT) == 8_000.0 and cash(CREDITOR) == 100_000.0 - 300.0 + 1_900.0
    assert len(svc2.list_payments(observer_id=OPERATOR_ID, case_id=cases["X"])) == 6

    # --- begin exit: no new orders, existing cases still served --------------
    svc2.begin_exit(service_id=SERVICE_ID, operator_id=OPERATOR_ID, note="closing book", now="2026-12-17T09:14:00+00:00")
    with pytest.raises(ServiceUnavailableError):
        svc2.request_quote(
            actor_id=CREDITOR,
            service_id=SERVICE_ID,
            request=guarantee_request(
                subject_id=ENTERPRISE,
                object_ref="business:new",
                guarantee_limit=500.0,
                obs_end="2026-12-17T09:30:00+00:00",
                challenge_window_seconds=60,
                payout_amount=400.0,
            ),
            request_key="exit-new-order",
            now="2026-12-17T09:14:00+00:00",
        )
    env.set_time("2026-12-17T09:15:00+00:00")
    y_tick = svc2.tick(now="2026-12-17T09:15:00+00:00")
    assert y_tick["errors"] == []
    assert [i["case_id"] for i in y_tick["no_objection_passes"]] == [cases["Y"]]
    assert y_tick["adapter_calls"] == 0
    y_claim = svc2.list_claims(OPERATOR_ID, cases["Y"])[0]
    assert y_claim["conclusion"] == CONCLUSION_DEFAULT_PASS and y_claim["investigated"] is False
    assert cash(OPERATING_ACCOUNT) == 200.0  # Y fee 100 released on pass

    # --- complete exit: a still-open case falls to INCOMPLETE (not a finding)
    svc2.complete_exit(service_id=SERVICE_ID, operator_id=OPERATOR_ID, note="exit complete", now="2026-12-17T09:16:00+00:00")
    env.set_time("2026-12-17T09:16:00+00:00")
    y_close = svc2.tick(now="2026-12-17T09:16:00+00:00")
    assert {c["case_id"] for c in y_close["cases_closed"]} == {cases["Y"]}
    env.set_time("2026-12-17T09:21:00+00:00")
    z_tick = svc2.tick(now="2026-12-17T09:21:00+00:00")
    assert z_tick["errors"] == []
    assert z_tick["adapter_calls"] == 0
    assert [i["case_id"] for i in z_tick["incomplete_records"]] == [cases["Z"]]
    z_claim_id = z_tick["incomplete_records"][0]["claim_id"]
    z_claim = svc2.get_claim(OPERATOR_ID, z_claim_id)
    assert z_claim["conclusion"] == CONCLUSION_INCOMPLETE
    assert z_claim["statement_kind"] == "OPINION"
    assert z_claim["investigated"] is False
    assert "not a finding" in blob(z_claim).lower() or "procedural" in blob(z_claim).lower()
    z_before_close = svc2.get_case(OPERATOR_ID, cases["Z"])
    assert z_before_close["fee_status"] == "ESCROWED"
    assert cash(OPERATING_ACCOUNT) == 200.0  # INCOMPLETE did not release Z's fee
    env.set_time("2026-12-17T09:22:00+00:00")
    z_close = svc2.tick(now="2026-12-17T09:22:00+00:00")
    assert {c["case_id"] for c in z_close["cases_closed"]} == {cases["Z"]}
    z_after = svc2.get_case(OPERATOR_ID, cases["Z"])
    assert z_after["status"] == "CLOSED"
    assert z_after["fee_status"] == "REFUNDED"
    assert z_after["guarantee_reserved"] == 0.0
    assert svc2.adapter_call_count() == 2  # exit / missing / incomplete never called the adapter
    # Z fee returned; Y fee retained; X payout once.
    rows = cash_rows()
    assert rows[CREDITOR] == 100_000.0 - 100.0 - 100.0 + 1_900.0  # X fee + Y fee spent, Z refunded, +payout
    assert rows[OPERATOR_ID] == 90_000.0
    assert rows[BOND_ACCOUNT] == 8_000.0
    assert rows[OPERATING_ACCOUNT] == 200.0
    assert rows[REVIEWER_OPERATING] == 100.0
    assert scenario_cash_total() == OPENING_CASH * 15
    assert _ledger_net() == 0.0
    for account_id, value in rows.items():
        if account_id.startswith("attestation:case:") and account_id.endswith(":escrow"):
            assert value == 0.0

    # --- non-completion is not an adverse finding; exit is a lifecycle fact ---
    op = query(OPERATOR_ID, SERVICE_ID, as_of=T6, limit=500, attestation=svc2)
    assert_no_scoring(op)
    op_cases = records_of(op, record_type="certification_case")
    assert {r["details"]["case_id"] for r in op_cases} == set(cases.values())
    z_record = next(r for r in op_cases if r["details"]["case_id"] == cases["Z"])
    assert z_record["details"]["fee_status_as_of"] == "REFUNDED"
    assert z_record["classification"] in {"completed_certification", "closed_without_statement"}
    lifecycle = records_of(op, category="service_lifecycle")
    assert {r["classification"] for r in lifecycle} == {"service_exiting", "service_exit"}
    assert all("not a finding" in r["summary"].lower() or "not an adverse" in r["summary"].lower() or "not by itself" in r["summary"].lower() for r in lifecycle)
    assert op["summary"]["attestation"]["service_non_completion"] >= 1
    assert op["summary"]["attestation"]["challenges_by_ruling"] == {"OVERTURNED": 1}
    assert op["summary"]["attestation"]["statements_by_conclusion"] == {
        "FOUND": 1,
        "DEFAULT_PASS": 1,
        "INCOMPLETE": 1,
    }
    # service_exit alone is not an adverse judgment on the subject
    assert not any("FRAUD" in blob(r).upper() for r in lifecycle)
    # Public sees only the service lifecycle facts (entering exit / exit); no
    # case, statement, challenge or guarantee record became public in this test.
    pub = query("public", SERVICE_ID, as_of=T6, limit=500, attestation=svc2)
    assert pub["coverage"]["visible_record_count"] == 2
    assert {r["classification"] for r in records_of(pub, category="service_lifecycle")} == {
        "service_exiting",
        "service_exit",
    }
    assert records_of(pub, category="statements") == []
    assert records_of(pub, category="certification_cases") == []
    for secret in list(cases.values()) + [ch_x]:
        assert secret not in blob(pub)
    assert pub["guarantees"]["layers"]["registered"]["status"] == "not_visible_to_observer"
    assert_no_scoring(pub)
