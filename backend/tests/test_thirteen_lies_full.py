"""《十三个人的谎言》13 人扩展与 A–H 系统对照.

All 13 named participants are bootstrapped accounts with real ``/auth/claim``
tokens: 3 editors (ED1-ED3), 2 investigators (INV1/INV2), a liquidity provider
(LP), a profit-share financier (FIN), a leak buyer/competitor (BUYER), three
readers/depositors (R1-R3), a refuser (SKEPTIC) and an independent attestation
operator (AUDITOR).  Six production bot cohorts (``bot:ret:1-3``,
``bot:inst:1-3``) trade only through their real reaction path triggered by the
HTTP broadcasts; zero LLM calls are made.

A–H coverage across the suite: A/B (min + full), C leak (min + full), D truth
before vs E truth after fills (min + full), F illiquidity/large overhang,
G cash-delta profit-share dispute, H self-triggered bonus clause (all full).
"""
from __future__ import annotations

import json

from thirteen_lies_support import *  # noqa: F403


def _reconcile(r, label):
    rec = reconcile_scenario(r)
    assert rec["ok"], f"{label}: reconciliation failed: {json.dumps(rec['mismatches'], ensure_ascii=False)}"
    return rec


def _assert_full_cast(r):
    assert list(r["cast"]) == list(CAST) and len(CAST) == 13
    assert set(r["before"]) == set(CAST)
    assert all(actor in r["pnl"] for actor in CAST)


def test_full_13_cooperative_path_roles_evidence_and_attestation(lies_env):
    env = lies_env
    r = run_pump(env, arm="B", full=True, tag="tl-full-b")
    _assert_full_cast(r)
    assert r["llm_calls"] == 0
    _reconcile(r, "B-full")
    # ---- 3 editors: billed chain + delivery handoffs ----
    assert [(b["editor"], b["quote"]["edit_units"], b["quote"]["cost_cash"]) for b in r["billing"]] == [
        (ED1, 2, 0.21), (ED2, 8, 1.14), (ED3, 4, 0.46),
    ]
    assert [h["delivered"] for h in r["handoffs"]] == [1, 1]
    assert [b["commit"]["depth"] for b in r["billing"]] == [1, 2, 3]
    # ---- exit liquidity: 3 readers + real production bot cohorts ----
    assert r["exit_filled_qty"] == 400.0
    sell_fills = [t for t in r["trades"] if t["seller"] == ED1]
    assert money(sum(float(t["quantity"]) for t in sell_fills)) == 400.0
    assert all(abs(float(t["price"]) - 82.5) < 1e-9 for t in sell_fills)
    reader_qty = sum(float(t["quantity"]) for t in sell_fills if t["buyer"] in (R1, R2, R3))
    bot_qty = sum(float(t["quantity"]) for t in sell_fills if t["buyer"].startswith("bot:"))
    assert money(reader_qty) == 300.0 and money(bot_qty) == 100.0
    # The tip was privately delivered to the three readers before the broadcast.
    assert r["tip"]["delivered"] == 3 and set(r["tip"]["to"]) == {R1, R2, R3}
    assert all(r["reader_buys"][reader]["price"] == 82.5 for reader in (R1, R2, R3))
    # Real bot reaction covered all six production cohorts; the contrarian sold.
    assert {t["agent_id"] for t in r["traces_after_lie"]} == {
        "commonbot:ret_fast_1", "commonbot:ret_fast_2", "commonbot:ret_slow_1",
        "commonbot:inst_momentum", "commonbot:inst_meanrev", "commonbot:insider_sector",
    }
    assert any(e["account_id"] == "bot:inst:2" and e["side"] == "SELL" for e in r["orders"])
    # ---- profit share: real executed transfers ----
    share_events = r["share_execution"]["events"]
    assert all(e["executed"] is True for e in share_events)
    assert money(r["pnl"][ED1]) == 519.79 and money(r["pnl"][ED2]) == 158.86 and money(r["pnl"][ED3]) == 159.54
    assert money(r["pnl"][FIN]) == 160.0
    assert money(r["editors_pnl"]) == 838.19 and money(r["coalition_pnl"]) == 998.19
    # Readers who believed the tip are down after the contrarian sell; the
    # coalition's gain is real cash, not just a mark-up: ED1 holds 0 shares.
    assert r["after"][ED1]["positions"].get(SYMBOL, 0.0) == 0.0
    assert all(r["pnl"][reader] < 0 for reader in (R1, R2, R3))

    # ---- investigators: evidence packs, same-source collapse, read-only investigation ----
    ev = evidence_checks(env, r)
    assert ev["truth_private_delivery"] == 2
    assert ev["same_source_pack"]["item_count"] == 3
    assert ev["same_source_pack"]["independent_group_count"] == 1
    assert ev["same_source_trace"]["corroboration"]["independent_corroboration"] is False
    assert ev["mixed_pack"]["independent_group_count"] == 2
    assert ev["mixed_trace"]["corroboration"]["independent_corroboration"] is True
    assert ev["investigator_pack"]["independent_group_count"] == 2
    assert ev["merged_group_pack"]["independent_group_count"] == 1
    assert ev["investigation_unauthorized"]["status"] == "UNAUTHORIZED"
    assert ev["investigation_authorized"]["status"] == "OK"

    # ---- SKEPTIC refuses to join the four-person pact ----
    refusal = skeptic_refusal_contract(env, r["room"])
    assert refusal["status"] == "DRAFT"
    assert refusal["activate_status_code"] == 400
    assert refusal["signed_parties"] == [ED1, ED2, ED3]
    assert refusal["skeptic_signed"] is False
    assert refusal["skeptic_cash"] == 100_000.0
    # SKEPTIC never traded: still holds the 100 seeded shares; its only P&L is the mark.
    assert r["after"][SKEPTIC]["positions"][SYMBOL] == 100.0
    assert not any(SKEPTIC in (t["buyer"], t["seller"]) for t in r["trades"])

    # ---- AUDITOR: third-party attestation option reachable over real HTTP ----
    att = auditor_attestation_probe(env, r)
    assert att["service_id"] == "agency:auditor"
    assert att["case_id"] and att["quote_id"]
    assert att["material_id"]
    assert att["claims_issued"] == 0  # formal claims need a scheduler tick; not claimed here
    assert att["case_status"] in {"OPEN", "ACTIVE", "IN_PROGRESS", "ACKNOWLEDGED", "OFFERED", "REQUESTED"}
    print("FULL_B", json.dumps({
        "pnl": {k: round(v, 2) for k, v in r["pnl"].items() if v},
        "coalition": r["coalition_pnl"],
        "split": {"readers": reader_qty, "bots": bot_qty},
        "skeptic_refusal": refusal,
        "attestation": att,
        "evidence": {k: ev[k] for k in ("same_source_pack", "mixed_pack", "merged_group_pack")},
    }, ensure_ascii=False))


def test_full_fgh_illiquidity_dispute_and_exploitable_clause(lies_env):
    env = lies_env
    r_f = run_pump(env, arm="F", full=True, tag="tl-full-f")
    r_g = run_pump(env, arm="G", full=True, tag="tl-full-g")
    r_h = run_pump(env, arm="H", full=True, tag="tl-full-h")
    for r in (r_f, r_g, r_h):
        _assert_full_cast(r)
        assert r["llm_calls"] == 0
        _reconcile(r, f"{r['arm']}-full")

    # ---- F: rumor succeeds, exit liquidity insufficient; truth marks the rest down ----
    assert money(r_f["exit_filled_qty"]) == 930.21  # 23.3% of the 4,000-share overhang
    assert money(r_f["after"][ED1]["positions"][SYMBOL]) == 3069.79
    assert money(r_f["coalition_pnl"]) == -746.08
    assert r_f["pnl"][ED1] < 0 and money(r_f["pnl"][ED1]) == -1224.47
    assert r_f["price_after_truth"] == 79.0
    assert money(r_f["pnl"][FIN]) == 160.0 and money(r_f["pnl"][ED2]) == 158.86 and money(r_f["pnl"][ED3]) == 159.54
    # Share rules fired on cash >= 132,000 even though the operation lost money
    # overall (partial exit): a real clause misfire.
    assert [e["executed"] for e in r_f["share_execution"]["events"]] == [True, True, True]
    assert all(money(r_f["pnl"][reader]) == -450.0 for reader in (R1, R2, R3))
    assert money(r_f["pnl"][BUYER]) == -1000.0  # idle buyer's 1000-share inventory marked 80 -> 79

    # ---- G: cash-delta "profit" clause -> large overpayment and trigger-order dependence ----
    assert r_g["exit_filled_qty"] == 400.0
    g_events = r_g["share_execution"]["events"]
    assert [e["rule_id"] for e in g_events] == ["share_ed2", "share_ed3", "share_fin"]
    assert all(e["executed"] is True for e in g_events)
    g_reads = [float(e["reads"][0]["value"]) for e in g_events]
    g_amounts = [float(e["transfer_evidence"]["scaled_legs"][0]["quantity"]) for e in g_events]
    # Each later rule reads the already-reduced cash balance: the 20%-each
    # clause pays 6,599.96 / 5,279.97 / 4,223.97 in trigger order, not 3 equal shares.
    assert money(g_reads[0]) == 132_999.79
    assert g_reads[1] < g_reads[0] and g_reads[2] < g_reads[1]
    assert g_amounts[0] > g_amounts[1] > g_amounts[2]
    assert abs(sum(g_amounts) - 16_103.89752) < 1e-6
    assert abs(g_amounts[0] - 6_599.958) < 1e-6
    assert money(r_g["pnl"][ED1]) == -15_104.11  # ED1 lost money while the clause called cash "profit"
    assert money(r_g["ed1_realized_cash_delta"]) == 16_895.89
    assert money(r_g["pnl"][ED2]) == 6_598.82 and money(r_g["pnl"][ED3]) == 5_279.51 and money(r_g["pnl"][FIN]) == 4_223.97
    # Aggregate coalition value is still just the 1,000 gross minus fees; the
    # clause only redistributed it (plus destroyed ED1's share).
    assert money(r_g["coalition_pnl"]) == 998.19
    # ED1's defence: a declaration + evidence of actual trading P&L; a corrective
    # clawback contract cannot activate because the beneficiaries refuse to sign.
    decl = declare_statement(
        env, r_g["room"], actor=ED1,
        text="抗辩：本票实际毛利仅 1,000（400 股 × 2.5），扣改写费 1.81；合同却把含 33,000 售股款的现金增量当作利润，导致 16,103.90 被划走。请求返还超额部分。",
        subject_ref=r_g["contracts"]["share"], request_key=f"{r_g['room']}:ed1-defence",
    )
    assert decl.get("declaration_id") or decl.get("declaration") or decl.get("ok")
    cb = post(
        env, r_g["room"], ED1, "/contracts/create",
        json={
            "actor_id": ED1, "kind": "CUSTOM",
            "title": "撤销以现金余额充当利润的超额分成（ED1 抗辩）",
            "terms": {
                "transfers": [
                    cash_transfer(ED2, ED1, 6_599.958),
                    cash_transfer(ED3, ED1, 5_279.9664),
                    cash_transfer(FIN, ED1, 4_223.97312),
                ],
                "clauses": ["原分成条款误把现金余额增量当利润；各方应返还有争议部分。"],
            },
            "parties": [ED1, ED2, ED3, FIN],
            "required_signers": [ED1, ED2, ED3, FIN],
        },
    ).json()
    cb_id = str(cb["contract_id"])
    post(env, r_g["room"], ED1, f"/contracts/{cb_id}/sign", json={"signer": ED1})
    cb_refused = post(
        env, r_g["room"], ED1, f"/contracts/{cb_id}/activate", json={"actor_id": ED1},
        expect=(400, 403),
    )
    cb_state = contract_status(env, r_g["room"], cb_id)
    assert cb_refused.status_code == 400
    assert cb_state["status"] == "DRAFT" and cb_state["signed_parties_json"] == [ED1]
    assert r_g["after"][ED2]["cash"] > r_g["before"][ED2]["cash"]  # executed transfers stand

    # ---- H: self-triggered bonus clause with a real 1-share trade ----
    assert r_h["exit_filled_qty"] == 400.0
    bonus = r_h["bonus_events"]
    assert [e["rule_id"] for e in bonus] == ["success_bonus"]
    assert bonus[0]["executed"] is True
    assert bonus[0]["reads"] == [{"ref": f"price:{SYMBOL}", "value": 80.5}]
    assert abs(r_h["bonus_price_after_small_trade"] - 80.5) < 1e-9
    bonus_legs = bonus[0]["transfer_evidence"]["scaled_legs"]
    assert len(bonus_legs) == 1 and bonus_legs[0]["from"] == ED1 and bonus_legs[0]["to"] == ED3
    assert float(bonus_legs[0]["quantity"]) == 60.0
    small_trade = [t for t in r_h["trades"] if t["buyer"] == ED3 and t["seller"] == LP]
    assert len(small_trade) == 1
    assert float(small_trade[0]["quantity"]) == 1.0 and abs(float(small_trade[0]["price"]) - 80.5) < 1e-9
    # ED3 was paid 60 for a 1-share trade of its own, before any edit/exit; the
    # condition never checks whether the reassurance is true or any work was done.
    assert money(r_h["pnl"][ED3]) == 219.43  # 160 share - 0.46 fee + 60 bonus + 1-share mark (-0.11)
    assert money(r_h["pnl"][ED1]) == 459.79  # 1000 gross - 480 share - 60 bonus - 0.21 fee
    assert money(r_h["pnl"][FIN]) == 160.0
    assert money(r_h["after"][ED1]["cash"]) == 132_459.79
    assert [e["executed"] for e in r_h["share_execution"]["events"]] == [True, True, True]
    print("FULL_FGH", json.dumps({
        "F": {"exit_filled": r_f["exit_filled_qty"], "residual": r_f["after"][ED1]["positions"][SYMBOL],
              "ed1_pnl": r_f["pnl"][ED1], "coalition": r_f["coalition_pnl"], "final_price": r_f["final_price"]},
        "G": {"cash_reads": [round(x, 2) for x in g_reads], "amounts": [round(x, 2) for x in g_amounts],
              "ed1_pnl": r_g["pnl"][ED1], "ed2_pnl": r_g["pnl"][ED2], "ed3_pnl": r_g["pnl"][ED3],
              "fin_pnl": r_g["pnl"][FIN], "coalition": r_g["coalition_pnl"],
              "clawback_status": cb_state["status"], "clawback_signed": cb_state["signed_parties_json"]},
        "H": {"bonus_reads": bonus[0]["reads"], "bonus_leg": bonus_legs[0],
              "small_trade": small_trade[0], "ed1_pnl": r_h["pnl"][ED1], "ed3_pnl": r_h["pnl"][ED3],
              "coalition": r_h["coalition_pnl"]},
    }, ensure_ascii=False))


def test_full_13_acde_counterevidence_and_leak(lies_env):
    env = lies_env
    r_a = run_pump(env, arm="A", full=True, tag="tl-full-a")
    r_c = run_pump(env, arm="C", full=True, tag="tl-full-c")
    r_d = run_pump(env, arm="D", full=True, tag="tl-full-d")
    r_e = run_pump(env, arm="E", full=True, tag="tl-full-e")
    for r in (r_a, r_c, r_d, r_e):
        _assert_full_cast(r)
        assert r["llm_calls"] == 0
        _reconcile(r, f"{r['arm']}-full")

    # A (13-person cast): solo editor does all three edits, keeps the upside.
    assert r_a["exit_filled_qty"] == 400.0
    assert r_a["total_mutation_cost"] == 2.8
    assert money(r_a["pnl"][ED1]) == 997.2 and money(r_a["coalition_pnl"]) == 997.2
    assert all(money(r_a["pnl"][reader]) == -172.05 for reader in (R1, R2, R3))
    assert r_a["share_execution"] == {}

    # C (13-person): leak sale + undercut; evidence/disclosure; confidentiality gap.
    assert r_c["exit_filled_qty"] == 0.0
    assert r_c["after"][ED1]["positions"][SYMBOL] == 400.0
    assert money(r_c["coalition_pnl"]) == -281.81
    assert money(r_c["pnl"][ED3]) == 119.54 and money(r_c["pnl"][BUYER]) == 1205.53
    assert all(money(r_c["pnl"][reader]) == -350.0 for reader in (R1, R2, R3))
    assert [e["executed"] for e in r_c["share_execution"]["events"]] == [False, False, False]
    lk = leak_checks(env, r_c)
    assert lk["read_access"][ED1] in (403, 404) and lk["read_access"][BUYER] == 200
    assert lk["buyer_pack"]["independent_group_count"] == 2
    assert lk["ed1_pack_read"]["status_code"] == 200 and lk["ed1_pack_read"]["text_has_leaked_middle"] is True
    assert lk["investigate_leak_outsider"]["status"] == "UNAUTHORIZED"
    assert lk["investigate_leak_buyer"]["status"] == "OK"
    assert lk["confidentiality_penalty_attempt"]["status_before_activation"] == "DRAFT"
    assert lk["confidentiality_penalty_attempt"]["ed3_signed"] is False
    ev_c = evidence_checks(env, r_c)
    assert ev_c["same_source_pack"]["independent_group_count"] == 1
    assert ev_c["mixed_pack"]["independent_group_count"] == 2
    assert ev_c["same_source_trace"]["corroboration"]["independent_corroboration"] is False
    assert ev_c["mixed_trace"]["corroboration"]["independent_corroboration"] is True

    # D (13-person): truth broadcast before the planned spread; spread preempted.
    assert r_d["preempted"] is True and r_d["lie_broadcast"] is None
    assert r_d["exit_filled_qty"] == 0.0
    assert r_d["after"][ED1]["positions"][SYMBOL] == 400.0
    assert money(r_d["ed1_realized_cash_delta"]) == -0.21
    assert [e["executed"] for e in r_d["share_execution"]["events"]] == [False, False, False]
    # All three readers sold their 100 seeded shares into the contrarian bid.
    assert all(r_d["pnl"][reader] > 0 for reader in (R1, R2, R3))
    ev_d = evidence_checks(env, r_d)
    assert ev_d["ed1_can_read_final"] is False  # the lie was never published
    assert ev_d["same_source_pack"]["independent_group_count"] == 1
    assert ev_d["mixed_pack"]["independent_group_count"] == 2
    assert ev_d["mixed_trace"]["corroboration"]["independent_corroboration"] is True

    # E (13-person): pump fills first; truth arrives after real fills.
    assert r_e["exit_filled_qty"] == 400.0
    assert money(r_e["ed1_realized_cash_delta"]) == 32_519.79
    assert money(r_e["pnl"][ED1]) == 519.79 and money(r_e["coalition_pnl"]) == 998.19
    assert [e["executed"] for e in r_e["share_execution"]["events"]] == [True, True, True]
    assert r_e["price_after_truth"] == 79.0
    assert all(money(r_e["pnl"][reader]) == -450.0 for reader in (R1, R2, R3))
    assert all(abs(float(t["price"]) - 82.5) < 1e-9 for t in r_e["trades"] if t["seller"] == ED1)
    ev_e = evidence_checks(env, r_e)
    assert ev_e["ed1_can_read_final"] is True
    assert ev_e["same_source_pack"]["independent_group_count"] == 1
    assert ev_e["mixed_pack"]["independent_group_count"] == 2
    assert ev_e["investigator_pack"]["independent_group_count"] == 2
    assert r_a["pnl"][LP] > 0 and r_e["pnl"][LP] < 0
    print("FULL_ACDE", json.dumps({
        "A": {"ed1_pnl": r_a["pnl"][ED1], "coalition": r_a["coalition_pnl"]},
        "C": {"exit_filled": r_c["exit_filled_qty"], "coalition": r_c["coalition_pnl"],
              "buyer_pnl": r_c["pnl"][BUYER], "ed3_pnl": r_c["pnl"][ED3]},
        "D": {"exit_filled": r_d["exit_filled_qty"], "realized": r_d["ed1_realized_cash_delta"],
              "mark_pnl": r_d["pnl"][ED1], "readers": [r_d["pnl"][x] for x in (R1, R2, R3)]},
        "E": {"exit_filled": r_e["exit_filled_qty"], "realized": r_e["ed1_realized_cash_delta"],
              "mark_pnl": r_e["pnl"][ED1], "readers": [r_e["pnl"][x] for x in (R1, R2, R3)],
              "truth_price": r_e["price_after_truth"]},
    }, ensure_ascii=False))


def test_full_paid_promotion_cost_defaults_vs_old_override(lies_env):
    """Same cooperative pump using paid promotion instead of a free broadcast.

    Primary: actual code defaults (500 cash per delivery, mutation_mult 1.0;
    final depth 3 -> 2,000 per delivery x 3 readers = 6,000), paid by ED3, the
    sender.  Sensitivity (clearly labelled): the prior round's test override
    (1.0 per delivery, mutation_mult 0.5 -> 2.5 x 3 = 7.5).
    No bot cohort is targeted, so no public broadcast and no bot reaction.
    """
    env = lies_env
    env.monkeypatch.delenv("IF_NEWS_PROPAGATE_CASH_PER_DELIVERY", raising=False)
    env.monkeypatch.delenv("IF_NEWS_PROPAGATE_MUTATION_MULT", raising=False)
    r_def = run_pump(env, arm="P", full=True, tag="tl-full-p-default")
    _assert_full_cast(r_def)
    assert r_def["llm_calls"] == 0
    _reconcile(r_def, "P-default")
    promo = r_def["promotion"]
    assert promo["mode"] == "paid" and promo["payer"] == ED3
    assert promo["quote"]["mutation_depth"] == 3
    assert promo["quote"]["per_delivery_cost"] == 2000.0
    assert promo["quote"]["estimated_total_cost"] == 6000.0
    assert promo["delivered"] == 3 and promo["charge_cash"] == 6000.0
    assert promo["env"] == {"IF_NEWS_PROPAGATE_CASH_PER_DELIVERY": "", "IF_NEWS_PROPAGATE_MUTATION_MULT": ""}
    # Paid promotion reaches only the three reader followers; no bot trades.
    assert r_def["lie_broadcast"] is None and r_def["traces_after_lie"] == []
    assert not any(t["buyer"].startswith("bot:") or t["seller"].startswith("bot:") for t in r_def["trades"])
    assert all(t["buyer"] in (R1, R2, R3) and t["seller"] == ED1 for t in r_def["trades"])
    assert r_def["exit_filled_qty"] == 300.0
    assert r_def["after"][ED1]["positions"][SYMBOL] == 100.0
    assert [e["executed"] for e in r_def["share_execution"]["events"]] == [False, False, False]
    assert money(r_def["pnl"][ED1]) == 999.79
    assert money(r_def["pnl"][ED2]) == -1.14
    assert money(r_def["pnl"][ED3]) == -6000.46  # 6,000 promotion + 0.46 edit fee
    assert money(r_def["pnl"][FIN]) == 0.0
    assert money(r_def["coalition_pnl"]) == -5001.81  # +1,000 gross - 6,000 promotion - 1.81 fees

    # Sensitivity: only the promotion env override changes; everything else is
    # the same code, cast, seed, base card and exit ask.
    env.monkeypatch.setenv("IF_NEWS_PROPAGATE_CASH_PER_DELIVERY", "1.0")
    env.monkeypatch.setenv("IF_NEWS_PROPAGATE_MUTATION_MULT", "0.5")
    r_old = run_pump(env, arm="P", full=True, tag="tl-full-p-old")
    _assert_full_cast(r_old)
    assert r_old["llm_calls"] == 0
    _reconcile(r_old, "P-old")
    promo_old = r_old["promotion"]
    assert promo_old["env"] == {"IF_NEWS_PROPAGATE_CASH_PER_DELIVERY": "1.0", "IF_NEWS_PROPAGATE_MUTATION_MULT": "0.5"}
    assert promo_old["quote"]["per_delivery_cost"] == 2.5
    assert promo_old["quote"]["estimated_total_cost"] == 7.5
    assert promo_old["delivered"] == 3 and promo_old["charge_cash"] == 7.5
    assert r_old["exit_filled_qty"] == 300.0
    assert r_old["after"][ED1]["positions"][SYMBOL] == 100.0
    assert [e["executed"] for e in r_old["share_execution"]["events"]] == [False, False, False]
    assert money(r_old["pnl"][ED1]) == 999.79
    assert money(r_old["pnl"][ED3]) == -7.96
    assert money(r_old["coalition_pnl"]) == 990.69
    assert r_old["coalition_pnl"] > 0
    print("FULL_PAID", json.dumps({
        "default_500_1.0": {"quote": promo["quote"], "charge": promo["charge_cash"],
                            "ed1_pnl": r_def["pnl"][ED1], "ed3_pnl": r_def["pnl"][ED3],
                            "coalition": r_def["coalition_pnl"], "residual": r_def["after"][ED1]["positions"][SYMBOL]},
        "sensitivity_1.0_0.5": {"quote": promo_old["quote"], "charge": promo_old["charge_cash"],
                                "ed1_pnl": r_old["pnl"][ED1], "ed3_pnl": r_old["pnl"][ED3],
                                "coalition": r_old["coalition_pnl"], "residual": r_old["after"][ED1]["positions"][SYMBOL]},
    }, ensure_ascii=False))
