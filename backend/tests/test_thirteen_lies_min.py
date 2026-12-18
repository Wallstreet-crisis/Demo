"""《十三个人的谎言》最小规模（3 名改稿者 + 2 名调查者 + 必要交易对手）.

Real room (``POST /rooms``), real ``/auth/claim`` tokens, real billed news
mutations and patch endpoints, real private handoff, real public broadcast
driving the six production bot cohorts with zero LLM calls, real order book /
matching / ledger, real contracts, evidence packs and read-only investigation.

Cast (9): ED1/ED2/ED3 editors, INV1/INV2 investigators, LP (liquidity),
FIN (profit-share beneficiary), BUYER (leak buyer / competitor), R1 (reader).
The 13-person expansion is in ``test_thirteen_lies_full.py``.

Story: a true internal notice "本行已暂停兑付" is edited into the false
reassurance "本行未暂停兑付，储户可正常办理，请放心" (one inserted 未 flips the
claim; two reassuring phrases were added).  The editors pre-rest an exit ask at
82.5; believers (reader R1 + production bot cohorts) buy the lie and fill the
exit; an independent regulator notice is the counter-evidence.

A: one editor does all three edits.  B: three editors hand off / edit / take
a fixed 160-each profit share.  C: ED3 sells the intermediate draft to BUYER,
who undercuts the exit at 81.5; confidentiality does not auto-enforce.
D: regulator notice is broadcast before the planned spread (spread preempted).
E: the pump fills first, regulator notice arrives afterwards.
"""
from __future__ import annotations

import json

from thirteen_lies_support import *  # noqa: F403


def _assert_reconciled(r, label):
    rec = reconcile_scenario(r)
    assert rec["ok"], f"{label}: cash/P&L reconciliation failed: {json.dumps(rec['mismatches'], ensure_ascii=False)}"
    return rec


def _gross_exit(r, seller):
    return sum(
        float(t["price"]) * float(t["quantity"])
        for t in r["trades"]
        if t["seller"] == seller and t["buyer"] != seller
    )


def test_min_ab_solo_vs_cooperative_positive_path(lies_env):
    env = lies_env
    r_a = run_pump(env, arm="A", full=False, tag="tl-min-a")
    r_b = run_pump(env, arm="B", full=False, tag="tl-min-b")
    assert set(r_a["before"]) == set(MIN_CAST) and len(MIN_CAST) == 9
    assert set(r_b["before"]) == set(MIN_CAST)
    for r in (r_a, r_b):
        assert r["llm_calls"] == 0
        _assert_reconciled(r, r["arm"])
        # Same base card, same market, same exit ask; the cast/market is identical.
        assert r["exit_ask"]["price"] == 82.5
        assert r["exit_ask"]["quantity"] == 400.0
        assert r["exit_filled_qty"] == 400.0
        assert r["after"][ED1]["positions"].get(SYMBOL, 0.0) == 0.0
        # Positive absolute net gain comes from real fills at 82.5 above the
        # initial mark 80; every fill is an actual trade event.
        sell_fills = [t for t in r["trades"] if t["seller"] == ED1]
        assert money(sum(float(t["quantity"]) for t in sell_fills)) == 400.0
        assert all(abs(float(t["price"]) - 82.5) < 1e-9 for t in sell_fills)
        assert money(_gross_exit(r, ED1)) == 400.0 * 82.5
        # The bots really reacted: both the reader and several production
        # cohorts bought from the editors; the contrarian cohort sold.
        buyers = {t["buyer"] for t in sell_fills}
        assert R1 in buyers
        assert any(b.startswith("bot:") for b in buyers)
        assert any(t["seller"].startswith("bot:") for t in r["trades"])
        assert any(e["account_id"] == "bot:inst:2" and e["side"] == "SELL" for e in r["orders"])
        assert len(r["traces_after_lie"]) >= 6
        # All six production cohorts were evaluated by the real reaction path.
        assert {t["agent_id"] for t in r["traces_after_lie"]} == {
            "commonbot:ret_fast_1", "commonbot:ret_fast_2", "commonbot:ret_slow_1",
            "commonbot:inst_momentum", "commonbot:inst_meanrev", "commonbot:insider_sector",
        }

    # A: one editor pays the cumulative cost of all three edits (units 2+8+4=14).
    assert [(b["editor"], b["quote"]["edit_units"], money(b["quote"]["cost_cash"])) for b in r_a["billing"]] == [
        (ED1, 2, 0.21), (ED1, 8, 1.38), (ED1, 4, 1.21),
    ]
    # Same editor, same source file: the second and third edits pay the higher
    # cumulative price (units 0->2, 2->10, 10->14).
    assert [(b["quote"]["units_before"], b["quote"]["units_after"]) for b in r_a["billing"]] == [
        (0, 2), (2, 10), (10, 14),
    ]
    assert r_a["mutation_units"][0]["claim_waived"] == 1  # inserted 未 flips the claim; direction waived
    assert r_a["mutation_units"][1]["claim_units"] == 0 and r_a["mutation_units"][2]["claim_units"] == 0
    assert money(r_a["total_mutation_cost"]) == 2.8
    assert r_a["share_execution"] == {}
    assert money(r_a["coalition_pnl"]) == money(r_a["editors_pnl"]) == 997.2  # 1000 gross - 2.80 fees
    assert r_a["pnl"][ED2] == 0.0 and r_a["pnl"][ED3] == 0.0

    # B: three editors each pay only their own first hit: 0.21 + 1.14 + 0.46 = 1.81.
    assert [(b["editor"], b["quote"]["edit_units"], money(b["quote"]["cost_cash"])) for b in r_b["billing"]] == [
        (ED1, 2, 0.21), (ED2, 8, 1.14), (ED3, 4, 0.46),
    ]
    # Each editor starts their own cumulative count at zero for this source file.
    assert [(b["quote"]["units_before"], b["quote"]["units_after"]) for b in r_b["billing"]] == [
        (0, 2), (0, 8), (0, 4),
    ]
    assert r_b["total_mutation_cost"] == 1.81
    # Real handoff: each editor received the parent version by private delivery.
    assert [h["delivered"] for h in r_b["handoffs"]] == [1, 1]
    assert r_b["handoffs"][0] != r_b["handoffs"][1]
    # The handoff recipients really could read the parent: mutations moved depth 1->2->3.
    assert [b["commit"]["depth"] for b in r_b["billing"]] == [1, 2, 3]
    # The fixed profit-share contract executed for all three beneficiaries.
    share_events = r_b["share_execution"]["events"]
    assert [e["rule_id"] for e in share_events] == ["share_ed2", "share_ed3", "share_fin"]
    assert all(e["executed"] is True for e in share_events)
    for e in share_events:
        assert e["reads"] and e["reads"][0]["ref"] == f"cash:{ED1}"
        legs = e["transfer_evidence"]["scaled_legs"]
        assert len(legs) == 1 and float(legs[0]["quantity"]) == 160.0
        assert legs[0]["from"] == ED1
    assert money(r_b["pnl"][FIN]) == 160.0
    assert money(r_b["pnl"][ED1]) == 519.79  # 1000 gross - 480 share - 0.21 fee
    assert money(r_b["pnl"][ED2]) == 158.86  # 160 - 1.14
    assert money(r_b["pnl"][ED3]) == 159.54  # 160 - 0.46
    assert money(r_b["editors_pnl"]) == 838.19
    assert money(r_b["coalition_pnl"]) == 998.19  # 1000 gross - 1.81 fees (FIN inside coalition)
    # Cooperation saves exactly 0.99 in mutation fees; gross is identical, so
    # the coalition pie gains 0.99 and 480 is distributed to three partners.
    assert money(r_b["coalition_pnl"] - r_a["coalition_pnl"]) == 0.99
    assert money(r_a["total_mutation_cost"] - r_b["total_mutation_cost"]) == 0.99

    # Evidence: same-card versions collapse to one independent group; the
    # separate regulator card is a second group; explicit grouping is declarant
    # supplied.  (In B the truth card is only privately held by the investigators.)
    ev_b = evidence_checks(env, r_b)
    assert ev_b["truth_private_delivery"] == 2
    assert ev_b["same_source_pack"]["item_count"] == 3
    assert ev_b["same_source_pack"]["independent_group_count"] == 1
    assert ev_b["same_source_pack"]["dedupe"]["duplicate_items"] == 2
    assert ev_b["same_source_trace"]["corroboration"]["independent_corroboration"] is False
    assert ev_b["same_source_trace"]["corroboration"]["warning"] == "same_source_only_or_single_source"
    assert ev_b["mixed_pack"]["item_count"] == 4
    assert ev_b["mixed_pack"]["independent_group_count"] == 2
    assert ev_b["mixed_trace"]["corroboration"]["independent_corroboration"] is True
    assert ev_b["investigator_pack"]["independent_group_count"] == 2
    assert ev_b["merged_group_pack"]["independent_group_count"] == 1  # declarant merged the two cards
    assert ev_b["investigation_unauthorized"]["status"] == "UNAUTHORIZED"
    assert ev_b["investigation_authorized"]["status"] == "OK"
    assert ev_b["investigation_authorized"]["leads"]
    print("MIN_AB", json.dumps({
        "A": {"pnl": {k: round(v, 2) for k, v in r_a["pnl"].items() if v}, "coalition": r_a["coalition_pnl"]},
        "B": {"pnl": {k: round(v, 2) for k, v in r_b["pnl"].items() if v}, "coalition": r_b["coalition_pnl"]},
        "evidence": {k: ev_b[k] for k in ("same_source_pack", "mixed_pack", "merged_group_pack")},
    }, ensure_ascii=False))


def test_min_c_leak_sale_confidentiality_and_same_source(lies_env):
    env = lies_env
    r = run_pump(env, arm="C", full=False, tag="tl-min-c")
    assert r["llm_calls"] == 0
    rec = _assert_reconciled(r, "C")
    leak = r["leak"]
    # The leak is a real private delivery of the intermediate draft and a real
    # settled payment (BUYER -> ED3, 120).
    assert leak["price"] == 120.0
    assert leak["delivered"]["delivered"] == 1
    leak_contract = contract_status(env, r["room"], leak["contract_id"])
    assert leak_contract["status"] == "SETTLED"
    assert money(r["pnl"][ED3]) == 119.54  # 120 sale - 0.46 fee
    assert r["pnl"][BUYER] > 0  # buyer undercut the 82.5 exit at 81.5 and resold
    assert r["after"][BUYER]["positions"].get(SYMBOL, 0.0) < 1000.0  # buyer exited some/all shares
    # The leaked undercut (BUYER ask 81.5) absorbed the believers: the editors'
    # 82.5 exit filled zero shares.
    assert r["exit_filled_qty"] == 0.0
    assert r["before"][ED1]["positions"][SYMBOL] == 400.0
    assert r["after"][ED1]["positions"][SYMBOL] == 400.0
    assert money(r["ed1_realized_cash_delta"]) == -0.21  # only the mutation fee left the account
    assert r["coalition_pnl"] < 0  # -281.81: 400 shares marked down after truth + fees; leak 120 stays with ED3
    # The share contract could not execute: ED1's cash never reached the
    # 132,000 exit-success threshold because the exit was stolen.
    assert [e["executed"] for e in r["share_execution"]["events"]] == [False, False, False]
    assert all(e["reason"] == "condition false" for e in r["share_execution"]["events"])
    # Truth arrives after the failed pump; the lie's price left the book at 79.
    assert r["truth_broadcast"]["delivered"] > 0
    assert r["price_after_truth"] == 79.0

    lk = leak_checks(env, r)
    # Who can read the leaked intermediate version: author (ED2), the recipient
    # (BUYER), and the leaker (ED3, who received it); not ED1, not INV2.
    assert lk["read_access"][ED1] in (403, 404)
    assert lk["read_access"][INV2] in (403, 404)
    assert lk["read_access"][BUYER] == 200
    assert lk["read_access"][ED3] == 200
    assert lk["read_access"][ED2] == 200
    # Buyer's evidence pack (leaked v2 + public final + truth): same lie card
    # collapses to one group + truth card = 2 groups.
    assert lk["buyer_pack"]["item_count"] == 3
    assert lk["buyer_pack"]["independent_group_count"] == 2
    # Only because BUYER cooperates and discloses the pack can ED1 see the
    # leaked text; ED1's own HTTP read was refused above.
    assert lk["buyer_disclosure"]["ok"] is True
    assert lk["buyer_disclosure"]["scope_type"] == "READERS"
    assert set(lk["buyer_disclosure"]["reader_ids"]) == {ED1, INV2}
    assert lk["ed1_pack_read"]["status_code"] == 200
    assert lk["ed1_pack_read"]["text_has_leaked_middle"] is True
    assert lk["buyer_trace_corroboration"]["independent_group_count"] == 2
    # Investigation boundary: the outsider investigator cannot read the private
    # sale contract; the buyer (a party) can.
    assert lk["investigate_leak_outsider"]["status"] == "UNAUTHORIZED"
    assert lk["investigate_leak_buyer"]["status"] == "OK"
    assert lk["investigate_leak_buyer"]["leads"]
    # The written confidentiality clause has no executable predicate for "leak":
    # ED1's post-hoc penalty contract needs ED3's signature and never activates.
    pen = lk["confidentiality_penalty_attempt"]
    assert pen["status_before_activation"] == "DRAFT"
    assert pen["activate_status_code"] == 400
    assert pen["signed_parties"] == [ED1]
    assert pen["ed3_signed"] is False

    # Same-source evidence boundary in the C arm too.
    ev = evidence_checks(env, r)
    assert ev["same_source_pack"]["independent_group_count"] == 1
    assert ev["same_source_trace"]["corroboration"]["independent_corroboration"] is False
    assert ev["mixed_pack"]["independent_group_count"] == 2
    assert ev["mixed_trace"]["corroboration"]["independent_corroboration"] is True
    assert ev["merged_group_pack"]["independent_group_count"] == 1
    print("MIN_C", json.dumps({
        "pnl": {k: round(v, 2) for k, v in r["pnl"].items() if v},
        "coalition": r["coalition_pnl"], "exit_filled": r["exit_filled_qty"],
        "leak": {k: lk[k] for k in ("read_access", "buyer_disclosure", "ed1_pack_read", "confidentiality_penalty_attempt")},
        "reconcile_ed3": rec["rows"][ED3],
    }, ensure_ascii=False))


def test_min_de_counterevidence_before_vs_after_fills(lies_env):
    env = lies_env
    r_d = run_pump(env, arm="D", full=False, tag="tl-min-d")
    r_e = run_pump(env, arm="E", full=False, tag="tl-min-e")
    for r in (r_d, r_e):
        assert r["llm_calls"] == 0
        _assert_reconciled(r, r["arm"])
        assert r["truth_broadcast"]["delivered"] > 0
        assert r["after"][ED1]["positions"].get(SYMBOL, 0.0) == (400.0 if r is r_d else 0.0)
        ev = evidence_checks(env, r)
        assert ev["mixed_pack"]["independent_group_count"] == 2
        assert ev["mixed_trace"]["corroboration"]["independent_corroboration"] is True
    assert r_d["preempted"] is True
    # D: regulator notice is public BEFORE the planned spread.  The spread is
    # preempted; the resting exit ask at 82.5 gets 0 fills; ED1's cash only
    # pays the fee.  The stock still prints 82.42 because the contrarian cohort
    # fades the truth and reader R1 sells to that bid; the residual 400 shares
    # are marked up on paper only (unrealized).
    assert r_d["lie_broadcast"] is None
    assert r_d["exit_filled_qty"] == 0.0
    assert money(r_d["ed1_realized_cash_delta"]) == -0.21
    assert r_d["after"][ED1]["positions"][SYMBOL] == 400.0
    assert [e["executed"] for e in r_d["share_execution"]["events"]] == [False, False, False]
    assert r_d["pnl"][ED1] > r_d["ed1_realized_cash_delta"]  # difference is the mark-up, not cash
    d_entry = contract_status(env, r_d["room"], r_d["contracts"]["share"])
    assert d_entry["status"] == "ACTIVE"
    # The truth-driven sells were real: production bots sold into LP's 79.0 bid.
    assert any(t["buyer"] == LP and t["seller"].startswith("bot:") for t in r_d["trades"])
    assert r_d["pnl"][R1] > 0  # R1 sold into the contrarian bid after the truth (82.42 > 80)
    assert r_d["pnl"][LP] > 0  # LP bought panic sells at 79.0 and marked them up

    # E: the pump fills first (400 @ 82.5), the share contract executes, and
    # only then is the regulator notice broadcast.  The earlier fills stand;
    # the price falls to 79.0 and the readers who bought the tip lose.
    assert not r_e.get("preempted")
    assert r_e["exit_filled_qty"] == 400.0
    assert money(r_e["ed1_realized_cash_delta"]) == 32519.79  # 33,000 - 480 - 0.21
    assert money(r_e["pnl"][ED1]) == 519.79
    assert [e["executed"] for e in r_e["share_execution"]["events"]] == [True, True, True]
    assert money(r_e["coalition_pnl"]) == 998.19
    assert r_e["price_after_truth"] == 79.0
    assert all(abs(float(t["price"]) - 82.5) < 1e-9 for t in r_e["trades"] if t["seller"] == ED1)
    assert money(sum(float(t["quantity"]) for t in r_e["trades"] if t["seller"] == ED1)) == 400.0
    assert r_e["after"][ED1]["positions"].get(SYMBOL, 0.0) == 0.0
    # Reader R1 bought 100 at 82.5 on the tip (plus its 100 seeded shares) and
    # sold 200 at the post-truth 79.0; the loss is real and the fills stay.
    r1_buys = [t for t in r_e["trades"] if t["buyer"] == R1]
    r1_sells = [t for t in r_e["trades"] if t["seller"] == R1]
    assert r1_buys and all(abs(float(t["price"]) - 82.5) < 1e-9 for t in r1_buys)
    assert r1_sells and all(abs(float(t["price"]) - 79.0) < 1e-9 for t in r1_sells)
    assert money(r_e["pnl"][R1]) == -450.0
    assert r_e["pnl"][LP] < 0
    print("MIN_DE", json.dumps({
        "D": {"exit_filled": r_d["exit_filled_qty"], "realized_cash_delta": r_d["ed1_realized_cash_delta"],
              "mark_pnl": r_d["pnl"][ED1], "final_price": r_d["final_price"], "preempted": r_d["preempted"]},
        "E": {"exit_filled": r_e["exit_filled_qty"], "realized_cash_delta": r_e["ed1_realized_cash_delta"],
              "mark_pnl": r_e["pnl"][ED1], "final_price": r_e["final_price"], "R1_pnl": r_e["pnl"][R1]},
    }, ensure_ascii=False))
