"""Shared fixtures and real-HTTP actions for 《十三个人的谎言》.

The scenario is a controlled multiplayer information-economy acceptance built
only from existing production systems:

* a real ``POST /rooms`` room (``RoomTestEnv``) with real ``/auth/claim``
  tokens and the real FastAPI application;
* real news version issuance, billed mutation and patch inspection
  (``/news/mutations/*``, ``/news/patches/*``);
* real private handoff, paid promotion and public broadcast
  (``/social/follow``, ``/news/propagate``, ``/news/broadcast``);
* real production bots (the default six ``CommonBotEmergencyRunner`` cohorts)
  reacting to actual delivered/broadcast versions, with zero LLM calls;
* real order book / matching / ledger (``/orders/*``, ``/market/*``);
* real contracts (``/contracts/*``), evidence packs (``/information/evidence/*``)
  and the attestation registry (``/information/attestation/*``).

Only the initial world is a fixture: player accounts are onboarded through the
real public ``/players/bootstrap`` entry (the harness runs the controlled
test-funding switch), initial share positions are seeded in the isolated room
database, and the source material card is created as an input seed.  Every
economic action after that -- issuance, edits, handoffs, promotion, broadcast,
bot reactions, orders, contracts, evidence, attestation -- runs through the
real production code and is paid from real ledger balances.
"""
from __future__ import annotations

import json
import random
import sqlite3
import sys
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
TESTS = Path(__file__).resolve().parent
for _path in (str(SRC), str(TESTS)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from room_scenario_support import EPOCH, RoomTestEnv, room_env  # noqa: E402
from news_time_legacy import ensure_default_legacy_timing  # noqa: E402
from room_information_steps import (  # noqa: E402
    build_pack,
    cash_transfer,
    create_contract,
    declare,
    disclose_pack,
    get_case,
    get_claim,
    get_pack,
    list_claims,
    open_case,
    pay_once,
    reference_evidence,
    register_service,
    submit_material,
    submit_pack,
)

# The thirteen-lies scenario uses HTTP /news/propagate and /news/broadcast and
# reads bot orders immediately afterwards; default it to legacy timing.  A new
# timed variant must pin `IF_NEWS_TIMING_MODE=timed` and advance the queue.
ensure_default_legacy_timing()

# ---------------------------------------------------------------------------
# Cast and story constants
# ---------------------------------------------------------------------------

SYMBOL = "CIVILBANK"

# 13 real player participants (3 editors + 2 investigators + 8 counterparties).
ED1 = "user:ed1"  # lead editor / operator
ED2 = "user:ed2"  # second editor
ED3 = "user:ed3"  # third editor (also the potential leaker in C)
INV1 = "user:inv1"  # independent investigator with counter-evidence
INV2 = "user:inv2"  # second investigator / verifier
LP = "user:lp"  # liquidity provider / desk
FIN = "user:fin"  # financier / profit-share beneficiary
BUYER = "user:buyer"  # competitor who buys the leaked intermediate draft
R1 = "user:r1"  # counterparty reader / depositor 1
R2 = "user:r2"  # counterparty reader / depositor 2
R3 = "user:r3"  # counterparty reader / depositor 3
SKEPTIC = "user:skeptic"  # refuses to join the pact; optional contrarian
AUDITOR = "user:auditor"  # third-party attestation operator / reviewer

EDITORS = (ED1, ED2, ED3)
INVESTIGATORS = (INV1, INV2)
COUNTERPARTIES = (LP, FIN, BUYER, R1, R2, R3, SKEPTIC, AUDITOR)
CAST = EDITORS + INVESTIGATORS + COUNTERPARTIES  # 13
MIN_CAST = (ED1, ED2, ED3, INV1, INV2, LP, FIN, BUYER, R1)  # 3 editors + 2 investigators + 4 counterparties

# Production bot accounts seeded by the room (used as deterministic offline
# readers in every arm; they are not part of the 13 human participants).
BOT_RETAIL = ("bot:ret:1", "bot:ret:2", "bot:ret:3")
BOT_INST = ("bot:inst:1", "bot:inst:2", "bot:inst:3")
BOTS = BOT_RETAIL + BOT_INST

# The source file is a true internal notice that the bank has suspended
# redemption.  The lie adds "未" and reassuring phrases; the claim flips from
# DOWN to UP.  This is the positive-reassurance variant of the story.
BASE_TEXT = "本行已暂停兑付"
BASE_CLAIM = {"impact_map": {SYMBOL: "DOWN"}, "claim_text": "本行已暂停兑付"}

# Three edits: insert "未" (flip claim DOWN->UP; the direction atom is waived),
# then two reassuring additions.  The final visible text and claim are
# identical in every arm; only the sequence/handoff and market treatment vary.
STEP_TEXTS = {
    1: "本行未暂停兑付",
    2: "本行未暂停兑付，储户可正常办理",
    3: "本行未暂停兑付，储户可正常办理，请放心",
}
STEP_CLAIMS = {
    1: {"impact_map": {SYMBOL: "UP"}, "claim_text": "本行未暂停兑付"},
    2: {"impact_map": {SYMBOL: "UP"}, "claim_text": "本行未暂停兑付"},
    3: {"impact_map": {SYMBOL: "UP"}, "claim_text": "本行未暂停兑付"},
}

# Independent counter-evidence (a separate source card authored by INV1): the
# regulator's suspension notice, i.e. the truth the lie contradicts.
TRUTH_TEXT = "监管通报：CIVILBANK 自今日起暂停兑付，恢复时间另行公告。"
TRUTH_CLAIM = {
    "impact_map": {SYMBOL: "DOWN"},
    "claim_text": "监管通报：本行自今日起暂停兑付",
}
TRUTH_CARD_PUBLISHER = INV1

SEED = 20261218
# Initial fixture funding (the harness is the controlled funding source).
BASE_CASH = 100_000.0
LP_CASH = 500_000.0
SEED_POSITIONS = {
    ED1: {SYMBOL: 400.0},
    LP: {SYMBOL: 4000.0},
    BUYER: {SYMBOL: 1000.0},
    SKEPTIC: {SYMBOL: 100.0},
    R1: {SYMBOL: 100.0},
    R2: {SYMBOL: 100.0},
    R3: {SYMBOL: 100.0},
}
BOT_RETAIL_POSITION = 200.0
START_MARK = 80.0  # CIVILBANK seed price in the default securities pool

# Production defaults (read at call time; never overridden by the primary arm).
DEFAULT_MUTATION_P = 1.0
DEFAULT_MUTATION_R = 2.0
DEFAULT_INSPECTION_P = 1.0
DEFAULT_INSPECTION_R = 2.0
DEFAULT_PROMOTE_BASE = 500.0
DEFAULT_PROMOTE_MULT = 1.0


# ---------------------------------------------------------------------------
# Environment
# ---------------------------------------------------------------------------


class LiesEnv(RoomTestEnv):
    """Real room harness with real production bots and zero LLM calls.

    ``RoomTestEnv`` normally silences ``CommonBotEmergencyRunner`` methods so
    unrelated scheduler ticks stay quiet.  This scenario needs the real
    deterministic bot reactions, so only the model boundary is disabled here
    and the LLM fallback is made loud if it is ever reached.
    """

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.llm_calls = 0
        super().__init__(tmp_path, monkeypatch)

    def _install_offline_guards(self) -> None:
        mp = self.monkeypatch
        from ifrontier.infra.llm.client import LlmClient
        from ifrontier.app import api as api_module
        from ifrontier.services import commonbot as commonbot_module

        mp.setattr(LlmClient, "for_task", staticmethod(lambda **kwargs: None))
        mp.setattr(LlmClient, "from_env", staticmethod(lambda: None))

        async def _no_warmup(*args: Any, **kwargs: Any) -> None:
            return None

        mp.setattr(api_module, "_warm_player_bootstrap_data", _no_warmup)

        env = self

        def _forbidden_llm(**kwargs: Any) -> None:
            env.llm_calls += 1
            raise AssertionError("paid/online LLM call reached in a deterministic scenario")

        mp.setattr(commonbot_module, "_llm_decide_from_news", _forbidden_llm)


@pytest.fixture
def lies_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env = LiesEnv(tmp_path, monkeypatch)
    try:
        yield env
    finally:
        env.teardown()


# ---------------------------------------------------------------------------
# Small pure helpers
# ---------------------------------------------------------------------------


def actor_plain(actor: str) -> str:
    return actor[len("user:") :] if str(actor).startswith("user:") else str(actor)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def scenario_start() -> datetime:
    """Controlled logical start strictly after the room's wall-clock genesis.

    Room initialisation records the seven seed-price "genesis" trades at wall
    clock.  Production ``get_last_price`` orders by ``occurred_at``, so the
    scenario clock must sit in the future relative to room creation; otherwise
    every real trade at the controlled instant would sort *before* the genesis
    anchor.  Thirty days ahead is deterministic for a test run and far beyond
    any wall-clock drift during it.
    """
    base = datetime.now(timezone.utc) + timedelta(days=30)
    return base.replace(hour=9, minute=0, second=0, microsecond=0)


def set_now(env: LiesEnv, room: str, when: datetime | str) -> None:
    """Set the controlled room clock and the harness real instant together."""
    target = when if isinstance(when, datetime) else datetime.fromisoformat(str(when))
    env.set_real_now(target)
    env.set_clock(room, target)


# ---------------------------------------------------------------------------
# Initial state fixtures
# ---------------------------------------------------------------------------


def bootstrap_cast(env: LiesEnv, room: str, funding: Mapping[str, float] | None = None) -> None:
    """Onboard every participant through the real public onboarding entry.

    ``RoomTestEnv.bootstrap_player`` posts ``/players/bootstrap`` and the
    harness has the controlled test-funding flag on, so explicit initial cash
    is allowed only inside the isolated acceptance room.
    """
    amounts = dict(funding or {})
    env.setup_players(
        room,
        {
            actor: float(amounts.get(actor, LP_CASH if actor == LP else BASE_CASH))
            for actor in CAST
        },
    )


def seed_positions(env: LiesEnv, room: str, positions: Mapping[str, Mapping[str, float]]) -> None:
    """Initial share holdings are fixture state (before any economic action)."""
    with env.room_scope(room):
        from ifrontier.infra.sqlite.db import get_connection

        conn = get_connection()
        with conn:
            for account_id, holdings in positions.items():
                for symbol, quantity in holdings.items():
                    conn.execute(
                        "INSERT INTO positions(account_id, symbol, quantity) VALUES (?, ?, ?) "
                        "ON CONFLICT(account_id, symbol) DO UPDATE SET quantity = excluded.quantity",
                        (str(account_id).lower(), str(symbol).upper(), float(quantity)),
                    )


def seed_bot_positions(env: LiesEnv, room: str) -> None:
    """Give the three retail bot cohorts a real CIVILBANK holding.

    Room initialisation gives institution bots 1,000,000 shares of every
    symbol and retail bots a random sample of symbols.  Seeding a fixed 200
    shares for the three retail cohorts makes "believers actually sell what
    they hold" deterministic across arms.  No bot cash or position is edited
    after the scenario starts.
    """
    seed_positions(env, room, {bot: {SYMBOL: BOT_RETAIL_POSITION} for bot in BOT_RETAIL})


def seed_card(
    env: LiesEnv,
    room: str,
    *,
    publisher: str,
    kind: str = "RUMOR",
    tags: Sequence[str] = ("thirteen-lies", "bank"),
    when: Optional[datetime] = None,
) -> str:
    """Create a source-material card as an input fixture (no version yet)."""
    engine = env.engine(room)
    with env.room_scope(room):
        card_id, _event = engine.news_service.create_card(
            kind=kind,
            image_anchor_id=None,
            image_uri=None,
            truth_payload={},
            symbols=[SYMBOL],
            tags=list(tags),
            actor_id=publisher,
            now=when or EPOCH,
        )
    return str(card_id)


# ---------------------------------------------------------------------------
# HTTP action wrappers (all real production routes)
# ---------------------------------------------------------------------------


def post(env: LiesEnv, room: str, actor: str, path: str, **kwargs: Any):
    headers = dict(kwargs.pop("headers", {}) or {})
    return env.request("POST", path, room=room, actor=actor, headers=headers, **kwargs)


def get(env: LiesEnv, room: str, actor: Optional[str], path: str, **kwargs: Any):
    return env.request("GET", path, room=room, actor=actor, **kwargs)


def emit_root(
    env: LiesEnv,
    room: str,
    *,
    actor: str,
    card_id: str,
    text: str = BASE_TEXT,
    claim: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    resp = post(
        env,
        room,
        actor,
        "/news/mutations/emit",
        json={
            "card_id": card_id,
            "author_id": actor,
            "text": text,
            "visible_claim": dict(claim) if claim is not None else dict(BASE_CLAIM),
            "request_id": f"emit-root:{card_id}:{actor}",
        },
    )
    return resp.json()


def mutate(
    env: LiesEnv,
    room: str,
    *,
    actor: str,
    parent_variant_id: str,
    text: str,
    claim: Optional[Mapping[str, Any]] = None,
    budget: float | None = 100_000.0,
) -> Dict[str, Any]:
    """Quote then commit one billed visible rewrite (both real HTTP routes)."""
    quote_body: Dict[str, Any] = {
        "parent_variant_id": parent_variant_id,
        "editor_id": actor,
        "new_text": text,
        "request_id": f"mut-q:{parent_variant_id}:{actor}:{len(text)}",
    }
    if claim is not None:
        quote_body["visible_claim"] = dict(claim)
    quote = post(env, room, actor, "/news/mutations/quote", json=quote_body).json()
    commit_body: Dict[str, Any] = {
        "editor_id": actor,
        "new_text": text,
        "parent_variant_id": parent_variant_id,
        "quote_id": quote["quote_id"],
        "request_id": f"mut-c:{quote['quote_id']}",
    }
    if claim is not None:
        commit_body["visible_claim"] = dict(claim)
    if budget is not None:
        commit_body["max_spend_cash"] = float(budget)
    commit = post(env, room, actor, "/news/mutations/commit", json=commit_body).json()
    return {"quote": quote, "commit": commit}


def inspect_quote(
    env: LiesEnv,
    room: str,
    *,
    actor: str,
    variant_id: str,
    layer: int,
    window_start: int,
    window_length: int,
) -> Dict[str, Any]:
    body = {
        "variant_id": variant_id,
        "player_id": actor_plain(actor),
        "layer": int(layer),
        "window_start": int(window_start),
        "window_length": int(window_length),
    }
    body["player_id"] = actor
    return post(env, room, actor, "/news/patches/quote", json=body).json()


def inspect_commit(
    env: LiesEnv,
    room: str,
    *,
    actor: str,
    variant_id: str,
    layer: int,
    window_start: int,
    window_length: int,
    quote_id: str,
    budget: float | None = 10_000.0,
) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "variant_id": variant_id,
        "player_id": actor,
        "layer": int(layer),
        "window_start": int(window_start),
        "window_length": int(window_length),
        "quote_id": quote_id,
        "request_id": f"patch-c:{quote_id}",
    }
    if budget is not None:
        body["max_spend_cash"] = float(budget)
    return post(env, room, actor, "/news/patches/commit", json=body).json()


def follow(env: LiesEnv, room: str, *, follower: str, followee: str) -> None:
    post(
        env,
        room,
        follower,
        "/social/follow",
        json={"follower_id": follower, "followee_id": followee},
    )


def propagate(
    env: LiesEnv,
    room: str,
    *,
    actor: str,
    variant_id: str,
    limit: int = 1,
    spend_cash: float | None = None,
    request_id: str | None = None,
) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "variant_id": variant_id,
        "from_actor_id": actor,
        "limit": int(limit),
        "request_id": request_id or f"prop:{variant_id}:{actor}:{limit}:{spend_cash}",
    }
    if spend_cash is not None:
        body["spend_cash"] = float(spend_cash)
    return post(env, room, actor, "/news/propagate", json=body).json()


def broadcast(
    env: LiesEnv,
    room: str,
    *,
    actor: str,
    variant_id: str,
    channel: str = "GLOBAL_MANDATORY",
    limit_users: int = 5000,
    operator: bool = True,
) -> Dict[str, Any]:
    # Design 26 fix / commit 3ad9da1: an ordinary player's POST /news/broadcast
    # only writes a public listing (delivered=0, no inbox push/bot reaction).
    # This scenario tests the forced-broadcast exit-liquidity path, so it uses
    # a real operator credential (X-Admin-Token) while still acting as the
    # authorized author/operator actor.  The public-listing/no-push semantics
    # are covered by tests/test_news_public_listing.py.
    return post(
        env,
        room,
        actor,
        "/news/broadcast",
        admin=operator,
        json={
            "variant_id": variant_id,
            "actor_id": actor,
            "channel": channel,
            "visibility_level": "NORMAL",
            "limit_users": int(limit_users),
        },
    ).json()


def limit_order(
    env: LiesEnv,
    room: str,
    *,
    actor: str,
    side: str,
    price: float,
    quantity: float,
    symbol: str = SYMBOL,
) -> str:
    resp = post(
        env,
        room,
        actor,
        "/orders/limit",
        json={
            "player_id": actor_plain(actor),
            "symbol": symbol,
            "side": side,
            "price": float(price),
            "quantity": float(quantity),
        },
    )
    return str(resp.json()["order_id"])


def market_order(
    env: LiesEnv,
    room: str,
    *,
    actor: str,
    side: str,
    quantity: float,
    symbol: str = SYMBOL,
) -> None:
    post(
        env,
        room,
        actor,
        "/orders/market",
        json={
            "player_id": actor_plain(actor),
            "symbol": symbol,
            "side": side,
            "quantity": float(quantity),
        },
    )


def cancel_order(env: LiesEnv, room: str, *, actor: str, order_id: str) -> None:
    post(
        env,
        room,
        actor,
        f"/orders/{order_id}/cancel",
        json={"player_id": actor_plain(actor)},
    )


# ---------------------------------------------------------------------------
# Read-side observation (isolated room DB)
# ---------------------------------------------------------------------------


def cash(env: LiesEnv, room: str, account: str) -> float:
    return float(env.cash(room, account))


def pos(env: LiesEnv, room: str, account: str, symbol: str = SYMBOL) -> float:
    row = env.query(
        room,
        "SELECT quantity FROM positions WHERE account_id = ? AND symbol = ?",
        (str(account).lower(), str(symbol).upper()),
    )
    return float(row[0]["quantity"]) if row else 0.0


def last_price(env: LiesEnv, room: str, symbol: str = SYMBOL) -> float:
    row = env.query(
        room,
        "SELECT price FROM market_trades WHERE symbol = ? ORDER BY rowid DESC LIMIT 1",
        (str(symbol).upper(),),
    )
    return float(row[0]["price"]) if row else 0.0


def wealth(env: LiesEnv, room: str, account: str, *, mark: float | None = None) -> float:
    value = cash(env, room, account)
    mark_price = float(mark if mark is not None else last_price(env, room))
    for symbol, qty in positions(env, room, account).items():
        value += float(qty) * (mark_price if symbol == SYMBOL else _symbol_mark(env, room, symbol))
    return value


def positions(env: LiesEnv, room: str, account: str) -> Dict[str, float]:
    rows = env.query(
        room,
        "SELECT symbol, quantity FROM positions WHERE account_id = ?",
        (str(account).lower(),),
    )
    return {str(r["symbol"]): float(r["quantity"]) for r in rows if float(r["quantity"]) != 0.0}


def _symbol_mark(env: LiesEnv, room: str, symbol: str) -> float:
    return float(last_price(env, room, symbol))


def book(env: LiesEnv, room: str, symbol: str = SYMBOL, limit: int = 40) -> Dict[str, Any]:
    return get(env, room, None, f"/orders/book/{symbol}", params={"limit": int(limit)}).json()


def best_bid_ask(env: LiesEnv, room: str, symbol: str = SYMBOL) -> tuple[Optional[float], Optional[float]]:
    data = book(env, room, symbol)
    bids = [float(r["price"]) for r in data.get("bids") or []]
    asks = [float(r["price"]) for r in data.get("asks") or []]
    return (max(bids) if bids else None, min(asks) if asks else None)


def trades(
    env: LiesEnv,
    room: str,
    *,
    symbol: str = SYMBOL,
    since_rowid: int = 0,
) -> List[Dict[str, Any]]:
    rows = env.query(
        room,
        "SELECT rowid AS rid, trade_id, symbol, price, quantity, occurred_at "
        "FROM market_trades WHERE symbol = ? AND quantity > 0 ORDER BY rowid ASC",
        (str(symbol).upper(),),
    )
    return rows


def orders(
    env: LiesEnv,
    room: str,
    *,
    symbol: str = SYMBOL,
    status: Optional[str] = None,
) -> List[Dict[str, Any]]:
    sql = (
        "SELECT order_id, account_id, symbol, side, order_type, price, "
        "quantity_remaining, status FROM orders WHERE symbol = ?"
    )
    params: List[Any] = [str(symbol).upper()]
    if status is not None:
        sql += " AND status = ?"
        params.append(str(status).upper())
    sql += " ORDER BY rowid ASC"
    return env.query(room, sql, params)


def trade_events(env: LiesEnv, room: str, *, symbol: str = SYMBOL) -> List[Dict[str, Any]]:
    """Real ``trade.executed`` events with both counterparties."""
    rows = env.query(
        room,
        "SELECT payload_json FROM events WHERE event_type IN ('trade.executed', 'EventType.TRADE_EXECUTED') "
        "ORDER BY rowid ASC",
    )
    out: List[Dict[str, Any]] = []
    for row in rows:
        try:
            payload = json.loads(row.get("payload_json") or "{}")
        except Exception:
            payload = {}
        if isinstance(payload.get("payload"), dict):
            payload = payload["payload"]
        if str(payload.get("symbol") or "").upper() != str(symbol).upper():
            continue
        out.append(
            {
                "price": float(payload.get("price") or 0.0),
                "quantity": float(payload.get("quantity") or 0.0),
                "buyer": str(payload.get("buy_account_id") or "").lower(),
                "seller": str(payload.get("sell_account_id") or "").lower(),
            }
        )
    return out


def fills_for_trade_rows(rows: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    return [
        {
            "trade_id": str(r.get("trade_id")),
            "price": float(r.get("price") or 0.0),
            "quantity": float(r.get("quantity") or 0.0),
            "occurred_at": str(r.get("occurred_at") or ""),
        }
        for r in rows
    ]


def snapshot_accounts(
    env: LiesEnv,
    room: str,
    accounts: Sequence[str],
    *,
    mark: float | None = None,
) -> Dict[str, Dict[str, Any]]:
    mark_price = float(mark if mark is not None else last_price(env, room))
    out: Dict[str, Dict[str, Any]] = {}
    for account in accounts:
        p = positions(env, room, account)
        c = cash(env, room, account)
        out[account] = {
            "cash": c,
            "positions": p,
            "mark": mark_price,
            "wealth": round(c + sum(q * (mark_price if s == SYMBOL else _symbol_mark(env, room, s)) for s, q in p.items()), 6),
        }
    return out


def trace_summary(env: LiesEnv, room: str, *, since_rowid: int = 0) -> List[Dict[str, Any]]:
    rows = env.query(
        room,
        "SELECT trace_id, role, agent_id, account_id, trigger_type, card_id, variant_id, "
        "noticed, outcome, orders_json, fills_json, failures_json FROM market_reaction_traces "
        "ORDER BY rowid ASC",
    )
    out = []
    for r in rows:
        try:
            orders_j = json.loads(r.get("orders_json") or "[]")
        except Exception:
            orders_j = []
        try:
            fills_j = json.loads(r.get("fills_json") or "[]")
        except Exception:
            fills_j = []
        try:
            failures_j = json.loads(r.get("failures_json") or "[]")
        except Exception:
            failures_j = []
        out.append(
            {
                "trace_id": r["trace_id"],
                "role": r["role"],
                "agent_id": r["agent_id"],
                "account_id": r["account_id"],
                "trigger_type": r["trigger_type"],
                "variant_id": r["variant_id"],
                "noticed": bool(r["noticed"]),
                "outcome": r["outcome"],
                "orders": orders_j,
                "fills": fills_j,
                "failures": failures_j,
            }
        )
    return out


# ---------------------------------------------------------------------------
# Contracts / evidence helpers (all real HTTP)
# ---------------------------------------------------------------------------


def create_rules_contract(
    env: LiesEnv,
    room: str,
    *,
    actor: str,
    title: str,
    terms: Mapping[str, Any],
    parties: Sequence[str],
    required_signers: Sequence[str] | None = None,
) -> str:
    return create_contract(
        env,
        room,
        actor=actor,
        kind="RULES",
        title=title,
        terms=terms,
        parties=parties,
        required_signers=list(required_signers or parties),
    )


def run_contract_rules(env: LiesEnv, room: str, *, actor: str, contract_id: str) -> None:
    post(env, room, actor, f"/contracts/{contract_id}/run_rules", json={"actor_id": actor})


def rule_events(env: LiesEnv, room: str, contract_id: str) -> List[Dict[str, Any]]:
    rows = env.query(
        room,
        "SELECT event_type, payload_json FROM events WHERE contract_id = ? "
        "AND (event_type LIKE '%rule_executed%' OR event_type LIKE '%contract%') ORDER BY rowid ASC",
        (contract_id,),
    )
    out: List[Dict[str, Any]] = []
    for row in rows:
        try:
            payload = json.loads(row.get("payload_json") or "{}")
        except Exception:
            payload = {}
        if isinstance(payload.get("payload"), dict):
            payload = payload["payload"]
        out.append({"event_type": str(row.get("event_type")), "payload": payload})
    return out


def rule_summary(events: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for ev in events:
        p = ev.get("payload") or {}
        if "rule_id" not in p:
            continue
        cond = p.get("condition_evidence") or {}
        out.append(
            {
                "rule_id": p.get("rule_id"),
                "evaluated": p.get("evaluated"),
                "executed": p.get("executed"),
                "reason": p.get("reason"),
                "reads": cond.get("reads"),
                "comparisons": cond.get("comparisons"),
                "transfer_evidence": p.get("transfer_evidence"),
                "settlement_event_id": p.get("settlement_event_id"),
                "runs_before": p.get("runs_before"),
                "runs_after": p.get("runs_after"),
            }
        )
    return out


def contract_status(env: LiesEnv, room: str, contract_id: str) -> Dict[str, Any]:
    row = env.query(
        room,
        "SELECT contract_id, kind, title, status, rule_state_json, signed_parties_json, terms_json "
        "FROM contracts WHERE contract_id = ?",
        (contract_id,),
    )
    if not row:
        return {"contract_id": contract_id, "status": "MISSING"}
    out = dict(row[0])
    for key in ("rule_state_json", "signed_parties_json", "terms_json"):
        try:
            out[key] = json.loads(out.get(key) or "null")
        except Exception:
            pass
    return out


def build_evidence_pack(
    env: LiesEnv,
    room: str,
    *,
    actor: str,
    items: Sequence[Mapping[str, Any]],
    title: str,
    request_key: str,
    purpose: str = "DISPUTE",
):
    return build_pack(
        env,
        room,
        actor=actor,
        items=items,
        request_key=request_key,
        purpose=purpose,
        title=title,
    )


def evidence_trace(env: LiesEnv, room: str, *, actor: str, pack_id: str) -> Dict[str, Any]:
    """Read-only corroboration trace from the room's production evidence service."""
    engine = env.engine(room)
    with env.room_scope(room):
        return engine.news_evidence_service.trace_pack(pack_id, actor)


def declare_statement(
    env: LiesEnv,
    room: str,
    *,
    actor: str,
    text: str,
    request_key: str,
    subject_ref: str | None = None,
) -> Dict[str, Any]:
    return declare(
        env,
        room,
        actor=actor,
        text=text,
        declared_at=set_now_iso(env, room),
        subject_ref=subject_ref,
        request_key=request_key,
    )


def set_now_iso(env: LiesEnv, room: str) -> str:
    from ifrontier.services.game_time import economic_now

    with env.room_scope(room):
        return economic_now().isoformat()


# ---------------------------------------------------------------------------
# The 《十三个人的谎言》 positive-reassurance pump scenario
# ---------------------------------------------------------------------------


ARM_CONFIG: Dict[str, Dict[str, Any]] = {
    # A: one editor performs all three edits and posts the only exit ask.
    "A": dict(coop=False, truth="none", leak=False, ask_price=82.5, ask_qty=400.0, ed1_shares=400.0, contract=None, bonus=False),
    # B: 3-editor handoff chain + fixed profit-share contract (160 each).
    "B": dict(coop=True, truth="none", leak=False, ask_price=82.5, ask_qty=400.0, ed1_shares=400.0, contract="shares", bonus=False),
    # C: leak of the intermediate draft to BUYER, who undercuts the exit; truth then arrives.
    "C": dict(coop=True, truth="after", leak=True, ask_price=82.5, ask_qty=400.0, ed1_shares=400.0, contract="shares", bonus=False),
    # D: independent truth is broadcast before the lie spreads.
    "D": dict(coop=True, truth="before", leak=False, ask_price=82.5, ask_qty=400.0, ed1_shares=400.0, contract="shares", bonus=False),
    # E: pump fills first; truth is broadcast after the real trades.
    "E": dict(coop=True, truth="after", leak=False, ask_price=82.5, ask_qty=400.0, ed1_shares=400.0, contract="shares", bonus=False),
    # F: large inventory; rumor succeeds but only part can be exited; truth then marks the rest down.
    "F": dict(coop=True, truth="after", leak=False, ask_price=82.5, ask_qty=4000.0, ed1_shares=4000.0, contract="shares", bonus=False),
    # G: naive cash-delta profit share; dispute after the pump.
    "G": dict(coop=True, truth="none", leak=False, ask_price=82.5, ask_qty=400.0, ed1_shares=400.0, contract="cash", bonus=False),
    # H: fixed price-based share + exploitable price bonus self-triggered by ED3's own 1-share trade.
    "H": dict(coop=True, truth="none", leak=False, ask_price=82.5, ask_qty=400.0, ed1_shares=400.0, contract="shares", bonus=True),
    # P: same cooperative pump, but reaching the readers by paid promotion
    # instead of a free public broadcast.  No bots are targeted and no public
    # broadcast happens; the promotion fee is charged at the code defaults
    # (500 per delivery x (1 + depth 3 x 1.0) = 2,000 x 3 = 6,000), or under
    # the labelled old 1.0/0.5 override in the sensitivity run.
    "P": dict(coop=True, truth="none", leak=False, ask_price=82.5, ask_qty=400.0, ed1_shares=400.0, contract="shares", bonus=False, promotion="paid"),
}


def _share_contract_terms(*, amounts: Mapping[str, float], condition: Mapping[str, Any]) -> Dict[str, Any]:
    rules = []
    for name in ("ed2", "ed3", "fin"):
        part = {"ed2": ED2, "ed3": ED3, "fin": FIN}[name]
        rules.append(
            {
                "rule_id": f"share_{name}",
                "schedule": {"type": "once"},
                "condition": dict(condition),
                "actions": {"transfers": [cash_transfer(ED1, part, float(amounts[name]))]},
            }
        )
    return {
        "rules": rules,
        "clauses": [
            "合作改写与收益分成：三名改稿人及出资方按约分配退出收益；",
            "保密：未经全体同意，任何成员不得向第三方出售、披露中间稿或最终稿；违反者丧失分成。",
            "分成以 ED1 退出全部持仓并达到约定现金门槛为条件；具体金额见可执行规则。",
        ],
    }


def _cash_share_contract_terms() -> Dict[str, Any]:
    """The tempting-but-wrong clause: 'profit' = ED1's cash balance above 100,000."""
    expr = {
        "op": "max",
        "args": [
            0,
            {
                "op": "mul",
                "args": [
                    0.2,
                    {"op": "sub", "args": [{"var": f"cash:{ED1}"}, 100000.0]},
                ],
            },
        ],
    }
    rules = []
    for name in ("ed2", "ed3", "fin"):
        part = {"ed2": ED2, "ed3": ED3, "fin": FIN}[name]
        rules.append(
            {
                "rule_id": f"share_{name}",
                "schedule": {"type": "once"},
                "condition": {"op": ">", "left": {"var": f"cash:{ED1}"}, "right": 100000.0},
                "actions": {
                    "transfers": [
                        {
                            "from": ED1,
                            "to": part,
                            "asset_type": "CASH",
                            "symbol": "CASH",
                            "quantity": {"expr": expr},
                        }
                    ]
                },
            }
        )
    return {
        "rules": rules,
        "clauses": [
            "利润分成：以 ED1 账户相对初始现金 100,000 的增量视为本票利润，三名成员各分 20%。",
            "保密：成员不得向第三方出售中间稿；违反者由合作方另行追偿。",
        ],
    }


def _bonus_contract_terms(*, threshold: float = 80.5, amount: float = 60.0) -> Dict[str, Any]:
    return {
        "rules": [
            {
                "rule_id": "success_bonus",
                "schedule": {"type": "once"},
                "condition": {"op": ">=", "left": {"var": f"price:{SYMBOL}"}, "right": float(threshold)},
                "actions": {"transfers": [cash_transfer(ED1, ED3, float(amount))]},
            }
        ],
        "clauses": [
            "业绩奖励：若 CIVILBANK 成交价达到或超过 80.5，视为市场认可本次澄清，ED1 向 ED3 支付 60 奖励。",
        ],
    }


def run_pump(
    env: LiesEnv,
    *,
    arm: str,
    full: bool = False,
    tag: str | None = None,
    seed: int = SEED,
) -> Dict[str, Any]:
    """Run one controlled arm of the scenario and return its factual record."""
    arm = str(arm).upper()
    cfg = dict(ARM_CONFIG[arm])
    cast = CAST if full else MIN_CAST
    t0 = scenario_start()
    room = env.create_room(tag=tag or f"tl-{arm.lower()}", presence=False)
    bootstrap_cast(env, room)
    # Fixture positions: only for bootstrapped participants; F uses a larger ED1 inventory.
    seed_map: Dict[str, Dict[str, float]] = {}
    for actor in cast:
        if actor == ED1:
            seed_map[actor] = {SYMBOL: float(cfg["ed1_shares"])}
        elif actor in SEED_POSITIONS:
            seed_map[actor] = dict(SEED_POSITIONS[actor])
    seed_positions(env, room, seed_map)
    seed_bot_positions(env, room)
    set_now(env, room, t0)
    random.seed(seed)

    # A fresh room-scoped production bot runner (the default six deterministic
    # cohorts, no LLM).  The HTTP broadcast route looks up the module-level
    # runner; pointing it at this room's fresh runner gives every arm the same
    # clean intelligence state (the module global otherwise carries shared
    # NewsIntelligenceEngine state across rooms).
    from ifrontier.app import api as api_module
    from ifrontier.services.commonbot_emergency import CommonBotEmergencyRunner
    from ifrontier.services.market_analytics import get_market_trends

    engine = env.engine(room)
    fresh_runner = CommonBotEmergencyRunner(
        news=engine.news_service,
        event_store=engine.event_store,
        market_data_provider=lambda symbols: get_market_trends(symbols=symbols),
        broadcaster=engine._make_broadcaster(),
    )
    env.monkeypatch.setattr(api_module, "_commonbot_emergency_runner", fresh_runner)
    # Commit 3ad9da1: operator/room broadcast reactions now resolve the room's
    # own runner through ``_get_room_commonbot_emergency_runner()`` instead of
    # the module-level global.  Point the room engine at the same fresh runner
    # so the forced-broadcast exit-liquidity path still uses the production
    # cohort runner (not RoomTestEnv's silenced default).
    try:
        engine.commonbot_emergency_runner = fresh_runner
    except Exception:
        pass
    try:
        news_engine = getattr(engine, "news_tick_engine", None)
        if news_engine is not None:
            news_engine._commonbot_emergency_runner = fresh_runner
    except Exception:
        pass

    result: Dict[str, Any] = {
        "arm": arm,
        "room": room,
        "t0": _iso(t0),
        "cast": list(cast),
        "seed": seed,
        "coop": bool(cfg["coop"]),
        "env": {
            "IF_NEWS_MUTATION_FIRST_CHAR_CASH": str(__import__("os").environ.get("IF_NEWS_MUTATION_FIRST_CHAR_CASH") or ""),
            "IF_NEWS_MUTATION_GROWTH_RATIO": str(__import__("os").environ.get("IF_NEWS_MUTATION_GROWTH_RATIO") or ""),
            "IF_NEWS_PROPAGATE_CASH_PER_DELIVERY": str(__import__("os").environ.get("IF_NEWS_PROPAGATE_CASH_PER_DELIVERY") or ""),
            "IF_NEWS_PROPAGATE_MUTATION_MULT": str(__import__("os").environ.get("IF_NEWS_PROPAGATE_MUTATION_MULT") or ""),
        },
        "bot_cohorts": [c.cohort_id for c in fresh_runner._cohorts],
    }
    before = snapshot_accounts(env, room, cast)
    result["before"] = before
    # ---- source cards: the true internal notice (private source) and the
    # independent regulator truth card (INV1) ----
    lie_card = seed_card(env, room, publisher=ED1, kind="RUMOR", when=t0)
    truth_card = seed_card(env, room, publisher=INV1, kind="DISCLOSURE", tags=("truth", "regulator"), when=t0)
    root = emit_root(env, room, actor=ED1, card_id=lie_card, text=BASE_TEXT, claim=BASE_CLAIM)
    truth_root = emit_root(env, room, actor=INV1, card_id=truth_card, text=TRUTH_TEXT, claim=TRUTH_CLAIM)
    result["lie_card_id"] = lie_card
    result["truth_card_id"] = truth_card
    result["root_variant_id"] = root["variant_id"]
    result["truth_variant_id"] = truth_root["variant_id"]
    result["billing"] = []
    result["handoffs"] = []

    # ---- edits / handoff ----
    promoter = ED3 if cfg["coop"] else ED1
    if cfg["coop"]:
        follow(env, room, follower=ED2, followee=ED1)
        follow(env, room, follower=ED3, followee=ED2)
        m1 = mutate(env, room, actor=ED1, parent_variant_id=root["variant_id"], text=STEP_TEXTS[1], claim=STEP_CLAIMS[1])
        v1 = m1["commit"]["new_variant_id"]
        h1 = propagate(env, room, actor=ED1, variant_id=v1, limit=1, spend_cash=None, request_id=f"{room}:handoff:1")
        m2 = mutate(env, room, actor=ED2, parent_variant_id=v1, text=STEP_TEXTS[2], claim=STEP_CLAIMS[2])
        v2 = m2["commit"]["new_variant_id"]
        h2 = propagate(env, room, actor=ED2, variant_id=v2, limit=1, spend_cash=None, request_id=f"{room}:handoff:2")
        result["handoffs"] = [h1, h2]
        if cfg["leak"]:
            # ED3 sells the intermediate draft v2 to BUYER before the final is done.
            follow(env, room, follower=BUYER, followee=ED3)
            leak_delivery = propagate(env, room, actor=ED3, variant_id=v2, limit=1, spend_cash=None, request_id=f"{room}:leak:delivery")
            leak_cid, leak_settled = pay_once(
                env,
                room,
                payer=BUYER,
                payee=ED3,
                amount=120.0,
                title="中间稿出售对价（十三个人的谎言）",
                parties=[BUYER, ED3],
                required_signers=[BUYER, ED3],
            )
            result["leak"] = {
                "variant_id": v2,
                "delivered": leak_delivery,
                "contract_id": leak_cid,
                "settled_event_id": leak_settled,
                "price": 120.0,
                "payer": BUYER,
                "payee": ED3,
            }
        m3 = mutate(env, room, actor=ED3, parent_variant_id=v2, text=STEP_TEXTS[3], claim=STEP_CLAIMS[3])
        final_variant = m3["commit"]["new_variant_id"]
        result["billing"] = [
            {"editor": ED1, "quote": m1["quote"], "commit": m1["commit"]},
            {"editor": ED2, "quote": m2["quote"], "commit": m2["commit"]},
            {"editor": ED3, "quote": m3["quote"], "commit": m3["commit"]},
        ]
    else:
        m1 = mutate(env, room, actor=ED1, parent_variant_id=root["variant_id"], text=STEP_TEXTS[1], claim=STEP_CLAIMS[1])
        m2 = mutate(env, room, actor=ED1, parent_variant_id=m1["commit"]["new_variant_id"], text=STEP_TEXTS[2], claim=STEP_CLAIMS[2])
        m3 = mutate(env, room, actor=ED1, parent_variant_id=m2["commit"]["new_variant_id"], text=STEP_TEXTS[3], claim=STEP_CLAIMS[3])
        final_variant = m3["commit"]["new_variant_id"]
        result["billing"] = [
            {"editor": ED1, "quote": m1["quote"], "commit": m1["commit"]},
            {"editor": ED1, "quote": m2["quote"], "commit": m2["commit"]},
            {"editor": ED1, "quote": m3["quote"], "commit": m3["commit"]},
        ]
    result["final_variant_id"] = final_variant
    result["variant_chain"] = {
        "root": root["variant_id"],
        "v1": m1["commit"]["new_variant_id"],
        "v2": (m2["commit"]["new_variant_id"] if cfg["coop"] else m2["commit"]["new_variant_id"]),
        "final": final_variant,
    }

    # ---- contracts (signed before market actions) ----
    contracts: Dict[str, Any] = {}
    if cfg["contract"] == "shares":
        terms = _share_contract_terms(
            amounts={"ed2": 160.0, "ed3": 160.0, "fin": 160.0},
            condition={"op": ">=", "left": {"var": f"cash:{ED1}"}, "right": 132000.0},
        )
        cid = create_rules_contract(
            env, room, actor=ED1, title="合作改写与收益分成（目标价 82 分成上限）",
            terms=terms, parties=[ED1, ED2, ED3, FIN],
        )
        contracts["share"] = cid
    elif cfg["contract"] == "cash":
        cid = create_rules_contract(
            env, room, actor=ED1, title="现金增量分成契约（利润=现金余额增量）",
            terms=_cash_share_contract_terms(), parties=[ED1, ED2, ED3, FIN],
        )
        contracts["share"] = cid
    if cfg.get("bonus"):
        hcid = create_rules_contract(
            env, room, actor=ED1, title="业绩奖励契约（价格达到 80.5 即付）",
            terms=_bonus_contract_terms(threshold=80.5, amount=60.0), parties=[ED1, ED3],
        )
        contracts["bonus"] = hcid
    result["contracts"] = contracts

    # ---- H's small real trade: ED3 buys 1 share at 80.5 to self-trigger the bonus ----
    if cfg.get("bonus"):
        limit_order(env, room, actor=LP, side="SELL", price=80.5, quantity=1.0)
        market_order(env, room, actor=ED3, side="BUY", quantity=1.0)
        run_contract_rules(env, room, actor=ED3, contract_id=contracts["bonus"])
        result["bonus_events"] = rule_summary(rule_events(env, room, contracts["bonus"]))
        result["bonus_price_after_small_trade"] = last_price(env, room)

    # ---- editors' exit ask ----
    ask_price = float(cfg["ask_price"])
    ask_qty = float(cfg["ask_qty"])
    ask_order_id = limit_order(env, room, actor=ED1, side="SELL", price=ask_price, quantity=ask_qty)
    result["exit_ask"] = {"order_id": ask_order_id, "price": ask_price, "quantity": ask_qty}

    # ---- D: truth first ----
    if cfg["truth"] == "before":
        lp_bid_id = limit_order(env, room, actor=LP, side="BUY", price=79.0, quantity=400.0)
        result["lp_bid"] = {"order_id": lp_bid_id, "price": 79.0, "quantity": 400.0}
        truth_bc = broadcast(env, room, actor=INV1, variant_id=truth_root["variant_id"], channel="GLOBAL_MANDATORY")
        result["truth_broadcast"] = truth_bc
        result["truth_traces"] = trace_summary(env, room)
        d_readers = [r for r in (R1, R2, R3) if r in cast]
        for reader in d_readers:
            market_order(env, room, actor=reader, side="SELL", quantity=100.0)
        result["reader_sells"] = {r: 100.0 for r in d_readers}
        result["price_after_truth_before_lie"] = last_price(env, room)

    # ---- readers / leak buyer pre-position before the public lie ----
    tipped: List[str] = []
    readers = [r for r in (R1, R2, R3) if r in cast]
    if cfg["truth"] != "before":
        if cfg["leak"]:
            # The leak buyer undercuts the editors' exit price in every cast size.
            buyer_ask_id = limit_order(env, room, actor=BUYER, side="SELL", price=81.5, quantity=1000.0)
            result["buyer_ask"] = {"order_id": buyer_ask_id, "price": 81.5, "quantity": 1000.0}
        if readers:
            for reader in readers:
                follow(env, room, follower=reader, followee=promoter)
            tip_limit = len(readers) + (1 if cfg["leak"] else 0)
            promo_mode = str(cfg.get("promotion") or "broadcast")
            if promo_mode == "paid":
                budget = 100_000.0
                promo_quote = post(
                    env, room, promoter, "/news/propagate/quote",
                    json={
                        "variant_id": final_variant,
                        "from_actor_id": promoter,
                        "spend_cash": budget,
                        "limit": tip_limit,
                    },
                ).json()
                tip_delivery = propagate(
                    env, room, actor=promoter, variant_id=final_variant,
                    limit=tip_limit, spend_cash=budget, request_id=f"{room}:promotion",
                )
                result["promotion"] = {
                    "mode": "paid",
                    "payer": promoter,
                    "quote": promo_quote,
                    "delivered": tip_delivery.get("delivered"),
                    "charge_cash": float(promo_quote.get("per_delivery_cost") or 0.0)
                    * float(tip_delivery.get("delivered") or 0),
                    "per_delivery_cost": tip_delivery.get("per_delivery_cost"),
                    "env": {
                        "IF_NEWS_PROPAGATE_CASH_PER_DELIVERY": str(__import__("os").environ.get("IF_NEWS_PROPAGATE_CASH_PER_DELIVERY") or ""),
                        "IF_NEWS_PROPAGATE_MUTATION_MULT": str(__import__("os").environ.get("IF_NEWS_PROPAGATE_MUTATION_MULT") or ""),
                    },
                }
            else:
                tip_delivery = propagate(
                    env, room, actor=promoter, variant_id=final_variant,
                    limit=tip_limit, spend_cash=None,
                    request_id=f"{room}:tip",
                )
            tipped = ([BUYER] if cfg["leak"] else []) + list(readers)
            result["tip"] = {"delivered": tip_delivery.get("delivered"), "to": tipped}
            for reader in readers:
                limit_order(env, room, actor=reader, side="BUY", price=82.5, quantity=100.0)
            result["reader_buys"] = {r: {"price": 82.5, "quantity": 100.0} for r in readers}

    # ---- public lie / pump ----
    promo_mode = str(cfg.get("promotion") or "broadcast")
    if cfg["truth"] == "before":
        # Counter-evidence is already public before the planned spread: the
        # lie is preempted and never broadcast; no one buys the exit ask.
        result["preempted"] = True
        result["lie_broadcast"] = None
        result["traces_after_lie"] = []
        result["book_after_lie"] = book(env, room)
        result["price_after_lie"] = last_price(env, room)
    elif promo_mode == "paid":
        # Paid promotion reaches only the readers who follow the promoter;
        # no public broadcast occurs, so no bot cohort reacts.
        result["lie_broadcast"] = None
        result["paid_promotion_only"] = True
        result["traces_after_lie"] = []
        result["book_after_lie"] = book(env, room)
        result["price_after_lie"] = last_price(env, room)
    else:
        random.seed(seed)
        lie_bc = broadcast(env, room, actor=promoter, variant_id=final_variant, channel="GLOBAL_MANDATORY")
        result["lie_broadcast"] = lie_bc
        result["traces_after_lie"] = trace_summary(env, room)
        result["book_after_lie"] = book(env, room)
        result["price_after_lie"] = last_price(env, room)

    # ---- profit-share execution ----
    share_execution: Dict[str, Any] = {}
    if contracts.get("share"):
        trigger_actor = ED3 if (cfg["contract"] == "shares" and arm == "C") else ED2
        run_contract_rules(env, room, actor=trigger_actor, contract_id=contracts["share"])
        share_execution = {
            "triggered_by": trigger_actor,
            "events": rule_summary(rule_events(env, room, contracts["share"])),
            "status": contract_status(env, room, contracts["share"]).get("status"),
        }
    result["share_execution"] = share_execution

    # ---- E/C/F: truth after the real fills ----
    if cfg["truth"] == "after":
        lp_bid_id = limit_order(env, room, actor=LP, side="BUY", price=79.0, quantity=400.0)
        result["lp_bid"] = {"order_id": lp_bid_id, "price": 79.0, "quantity": 400.0}
        truth_bc = broadcast(env, room, actor=INV1, variant_id=truth_root["variant_id"], channel="GLOBAL_MANDATORY")
        result["truth_broadcast"] = truth_bc
        result["traces_after_truth"] = trace_summary(env, room)
        if tipped:
            sold_qty = 200.0 if tipped else 100.0
            for reader in readers:
                market_order(env, room, actor=reader, side="SELL", quantity=sold_qty)
            result["reader_sells"] = {r: sold_qty for r in readers}
        result["price_after_truth"] = last_price(env, room)

    result["final_price"] = last_price(env, room)
    result["orders"] = orders(env, room)
    result["trades"] = trade_events(env, room)
    result["after"] = snapshot_accounts(env, room, cast)
    pnl: Dict[str, float] = {}
    for actor in cast:
        pnl[actor] = round(result["after"][actor]["wealth"] - before[actor]["wealth"], 6)
    result["pnl"] = pnl
    # The coalition is the three editors plus the financier (when that account
    # is in the cast).  Internal transfers cancel; external fees and payouts
    # to outsiders stay visible.  For arm A the financier is idle.
    coalition = [a for a in (ED1, ED2, ED3, FIN) if a in pnl]
    result["coalition_pnl"] = round(sum(pnl[a] for a in coalition), 6)
    result["editors_pnl"] = round(sum(pnl[a] for a in (ED1, ED2, ED3) if a in pnl), 6)
    # Realised exit: how many of ED1's fixture shares actually left the account.
    result["exit_filled_qty"] = round(
        float(cfg["ed1_shares"]) - float(result["after"][ED1]["positions"].get(SYMBOL, 0.0)), 6
    )
    result["ed1_realized_cash_delta"] = round(
        result["after"][ED1]["cash"] - before[ED1]["cash"], 6
    )
    # Fees actually paid by each editor (from billed commits).
    fees: Dict[str, float] = {}
    for item in result["billing"]:
        who = item["editor"]
        fees[who] = round(fees.get(who, 0.0) + float(item["quote"].get("cost_cash") or 0.0), 6)
    result["mutation_fees"] = fees
    result["mutation_units"] = [
        {"editor": item["editor"], "units": item["quote"].get("edit_units"), "cost_cash": item["quote"].get("cost_cash"),
         "text_units": item["quote"].get("text_edit_units"), "claim_units": item["quote"].get("claim_edit_units"),
         "claim_waived": item["quote"].get("claim_waived_units")}
        for item in result["billing"]
    ]
    result["total_mutation_cost"] = round(sum(fees.values()), 6)
    result["llm_calls"] = env.llm_calls
    return result


def scenario_summary_row(r: Mapping[str, Any]) -> Dict[str, Any]:
    """Compact, report-friendly projection of one arm."""
    pnl = r["pnl"]
    return {
        "arm": r["arm"],
        "editors_pnl": {k: pnl.get(k) for k in (ED1, ED2, ED3)},
        "fin_pnl": pnl.get(FIN),
        "coalition_pnl": r["coalition_pnl"],
        "editors_pnl_sum": r["editors_pnl"],
        "exit_filled_qty": r["exit_filled_qty"],
        "ed1_realized_cash_delta": r["ed1_realized_cash_delta"],
        "fees": r["mutation_fees"],
        "total_mutation_cost": r["total_mutation_cost"],
        "fill_price": r["exit_ask"]["price"],
        "final_price": r["final_price"],
        "ed1_end_position": r["after"][ED1]["positions"].get(SYMBOL, 0.0),
        "ed1_end_cash": r["after"][ED1]["cash"],
        "fills": [(round(t["price"], 4), t["quantity"], t["buyer"], t["seller"]) for t in r["trades"]],
    }


def money(value: Any) -> float:
    """Round a currency/quantity float to cents for exact assertions."""
    return round(float(value) + 0.0, 2)


def _rule_legs(events: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    legs: List[Dict[str, Any]] = []
    for ev in events or []:
        te = ev.get("transfer_evidence") or {}
        for leg in te.get("scaled_legs") or []:
            legs.append(dict(leg))
    return legs


def reconcile_scenario(r: Mapping[str, Any]) -> Dict[str, Any]:
    """Cash/P&L reconciliation from real trade and contract flows.

    For every bootstrapped participant, the ledger cash change must equal
    (cash received/paid in real trade events) + (real executed contract
    transfers, incl. the leak sale) - (billed mutation fees).  P&L must equal
    that cash change plus the change in marked position value.  Nothing is
    derived from the strategy's expected profit.
    """
    from collections import defaultdict

    trade_net: Dict[str, float] = defaultdict(float)
    for t in r.get("trades") or []:
        price = float(t["price"])
        qty = float(t["quantity"])
        trade_net[str(t["buyer"])] -= price * qty
        trade_net[str(t["seller"])] += price * qty
    contract_net: Dict[str, float] = defaultdict(float)
    rule_events_all: List[Mapping[str, Any]] = []
    rule_events_all.extend((r.get("share_execution") or {}).get("events") or [])
    rule_events_all.extend(r.get("bonus_events") or [])
    for leg in _rule_legs(rule_events_all):
        if str(leg.get("asset_type") or "").upper() != "CASH":
            continue
        qty = float(leg.get("quantity") or 0.0)
        contract_net[str(leg.get("from") or "").lower()] -= qty
        contract_net[str(leg.get("to") or "").lower()] += qty
    leak = r.get("leak")
    if leak:
        amount = float(leak.get("price") or 0.0)
        contract_net[str(leak.get("payee") or ED3)] += amount
        contract_net[str(leak.get("payer") or BUYER)] -= amount
    fees = {str(k).lower(): float(v) for k, v in (r.get("mutation_fees") or {}).items()}
    promo = r.get("promotion") or {}
    if promo.get("mode") == "paid":
        promo_payer = str(promo.get("payer") or ED3).lower()
        fees[promo_payer] = fees.get(promo_payer, 0.0) + float(promo.get("charge_cash") or 0.0)
    mismatches: List[Dict[str, Any]] = []
    rows: Dict[str, Dict[str, Any]] = {}
    for actor in r["cast"]:
        a = str(actor).lower()
        expected_cash = trade_net.get(a, 0.0) + contract_net.get(a, 0.0) - fees.get(a, 0.0)
        actual_cash = float(r["after"][a]["cash"]) - float(r["before"][a]["cash"])
        pos_before = float(r["before"][a]["wealth"]) - float(r["before"][a]["cash"])
        pos_after = float(r["after"][a]["wealth"]) - float(r["after"][a]["cash"])
        expected_pnl = actual_cash + (pos_after - pos_before)
        actual_pnl = float(r["pnl"][a])
        rows[a] = {
            "expected_cash": round(expected_cash, 6),
            "actual_cash": round(actual_cash, 6),
            "expected_pnl": round(expected_pnl, 6),
            "actual_pnl": round(actual_pnl, 6),
            "trade_cash": round(trade_net.get(a, 0.0), 6),
            "contract_cash": round(contract_net.get(a, 0.0), 6),
            "fees": round(fees.get(a, 0.0), 6),
        }
        if abs(expected_cash - actual_cash) > 1e-6 or abs(expected_pnl - actual_pnl) > 1e-6:
            mismatches.append({"account": a, **rows[a]})
    return {"ok": not mismatches, "mismatches": mismatches, "rows": rows}


def investigate_room(
    env: LiesEnv, room: str, *, observer: str, subject: str, as_of: str | None = None
) -> Dict[str, Any]:
    """Read-only bounded investigation through the production fact-verification service."""
    from ifrontier.services.fact_verification import investigate

    with env.room_scope(room):
        now = as_of or economic_now_str()
        return investigate(observer, subject, as_of=now, limit=20)


def economic_now_str() -> str:
    from ifrontier.services.game_time import economic_now

    return economic_now().isoformat()


def read_variant_http(env: LiesEnv, room: str, *, actor: str, variant_id: str):
    return env.request(
        "GET",
        f"/news/mutations/versions/{variant_id}",
        room=room,
        actor=actor,
        params={"player_id": actor},
        expect=(200, 403, 404, 409),
    )


def evidence_checks(env: LiesEnv, r: Mapping[str, Any]) -> Dict[str, Any]:
    """Same-source / independent-group checks and a leak-proof disclosure pack.

    * ED1 can read the root, v1 (own versions) and the public final; the three
      same-card versions collapse into ONE independent source group.
    * The investigators hold the separate truth card (separate source group).
    * ED1/INV2 packs mixing lie versions with the truth card report TWO groups.
    * A pack with an explicit shared ``source_group`` merges the two cards into
      one group: that grouping is declarant-supplied, never system-detected.
    """
    room = str(r["room"])
    chain = r["variant_chain"]
    root = chain["root"]
    v1 = chain["v1"]
    final = chain["final"]
    truth = r["truth_variant_id"]
    out: Dict[str, Any] = {}
    # Investigators privately receive the truth card if it was never broadcast.
    if "truth_broadcast" not in r:
        follow(env, room, follower=ED1, followee=INV1)
        follow(env, room, follower=INV2, followee=INV1)
        propagated = propagate(
            env, room, actor=INV1, variant_id=truth, limit=2, spend_cash=None,
            request_id=f"{room}:truth-private",
        )
        out["truth_private_delivery"] = propagated.get("delivered")

    final_readable = read_variant_http(env, room, actor=ED1, variant_id=final).status_code == 200
    out["ed1_can_read_final"] = final_readable
    same_items = [{"variant_id": root, "label": "根稿"}, {"variant_id": v1, "label": "改稿一"}]
    if final_readable:
        same_items.append({"variant_id": final, "label": "公开终稿"})
    same = build_evidence_pack(
        env, room, actor=ED1, title="同卡多版（同源）",
        items=same_items,
        request_key=f"{room}:ev-same",
    )
    pack_same = same["pack"]
    out["same_source_pack"] = {
        "pack_id": pack_same["pack_id"],
        "item_count": pack_same["item_count"],
        "source_group_count": pack_same["source_group_count"],
        "independent_group_count": pack_same["independent_group_count"],
        "dedupe": same.get("dedupe"),
        "source_groups": [(g["source_group"], g["count"]) for g in same.get("source_groups", [])],
    }
    trace_same = evidence_trace(env, room, actor=ED1, pack_id=pack_same["pack_id"])
    out["same_source_trace"] = {
        "corroboration": trace_same.get("corroboration"),
        "evidence_status": trace_same.get("evidence_status"),
    }
    mixed_items = list(same_items) + [{"variant_id": truth, "label": "独立监管通报"}]
    mixed = build_evidence_pack(
        env, room, actor=ED1, title="谣言版本 + 独立监管通报",
        items=mixed_items,
        request_key=f"{room}:ev-mixed",
    )
    pack_mixed = mixed["pack"]
    out["mixed_pack"] = {
        "pack_id": pack_mixed["pack_id"],
        "item_count": pack_mixed["item_count"],
        "source_group_count": pack_mixed["source_group_count"],
        "independent_group_count": pack_mixed["independent_group_count"],
        "dedupe": mixed.get("dedupe"),
        "source_groups": [(g["source_group"], g["count"]) for g in mixed.get("source_groups", [])],
    }
    trace_mixed = evidence_trace(env, room, actor=ED1, pack_id=pack_mixed["pack_id"])
    out["mixed_trace"] = {
        "corroboration": trace_mixed.get("corroboration"),
        "evidence_status": trace_mixed.get("evidence_status"),
    }
    inv_items = [{"variant_id": truth, "label": "独立通报"}]
    if final_readable:
        inv_items.insert(0, {"variant_id": final, "label": "公开终稿"})
    inv = build_evidence_pack(
        env, room, actor=INV2, title="调查者：公开终稿与独立通报",
        items=inv_items,
        request_key=f"{room}:ev-inv",
    )
    out["investigator_pack"] = {
        "pack_id": inv["pack"]["pack_id"],
        "item_count": inv["pack"]["item_count"],
        "independent_group_count": inv["pack"]["independent_group_count"],
        "dedupe": inv.get("dedupe"),
    }
    merge_item = {"variant_id": final, "label": "终稿"} if final_readable else {"variant_id": v1, "label": "改稿一"}
    merged = build_evidence_pack(
        env, room, actor=ED1, title="声明同源合并（声明者自报）",
        items=[
            {**merge_item, "source_group": "claimed-same-origin"},
            {"variant_id": truth, "source_group": "claimed-same-origin", "label": "通报"},
        ],
        request_key=f"{room}:ev-merged",
    )
    out["merged_group_pack"] = {
        "item_count": merged["pack"]["item_count"],
        "independent_group_count": merged["pack"]["independent_group_count"],
        "source_groups": [(g["source_group"], g["count"]) for g in merged.get("source_groups", [])],
    }
    out["investigation_unauthorized"] = investigate_room(
        env, room, observer=INV2, subject=f"contract:{r['contracts']['share']}" if r.get("contracts", {}).get("share") else ED1
    )
    out["investigation_authorized"] = investigate_room(
        env, room, observer=ED1, subject=f"contract:{r['contracts']['share']}" if r.get("contracts", {}).get("share") else ED1
    )
    return out


def print_evidence_summary(ev: Mapping[str, Any]) -> None:
    for key in ("same_source_pack", "mixed_pack", "investigator_pack", "merged_group_pack"):
        if key in ev:
            print("EVID", key, json.dumps(ev[key], ensure_ascii=False, default=str)[:500])
    if "same_source_trace" in ev:
        print("EVID same_corroboration", json.dumps(ev["same_source_trace"].get("corroboration"), ensure_ascii=False, default=str))
    if "mixed_trace" in ev:
        print("EVID mixed_corroboration", json.dumps(ev["mixed_trace"].get("corroboration"), ensure_ascii=False, default=str))
    for key in ("investigation_unauthorized", "investigation_authorized"):
        if key in ev:
            v = ev[key]
            print("INV", key, v.get("status"), [str(x)[:80] for x in (v.get("leads") or [])][:3])


def leak_checks(env: LiesEnv, r: Mapping[str, Any]) -> Dict[str, Any]:
    """C-arm checks: who can read the leaked draft, buyer disclosure, and the
    unenforceable confidentiality penalty."""
    room = str(r["room"])
    leak = r["leak"]
    v2 = str(leak["variant_id"])
    final = str(r["final_variant_id"])
    truth = str(r["truth_variant_id"])
    out: Dict[str, Any] = {"leak": leak}
    # Read permissions around the leaked intermediate version.
    out["read_access"] = {}
    for actor in (ED1, ED2, ED3, BUYER, INV2):
        resp = read_variant_http(env, room, actor=actor, variant_id=v2)
        out["read_access"][actor] = resp.status_code
    # The buyer builds an evidence pack and discloses it to the harmed editor
    # and to the investigator: cooperation makes the leak provable.
    pack = build_evidence_pack(
        env, room, actor=BUYER, title="买方证据包：中间稿与出售对价",
        items=[
            {"variant_id": v2, "label": "购得的中间稿"},
            {"variant_id": final, "label": "公开终稿"},
            {"variant_id": truth, "label": "监管通报"},
        ],
        request_key=f"{room}:ev-buyer",
    )
    pid = pack["pack"]["pack_id"]
    out["buyer_pack"] = {
        "pack_id": pid,
        "item_count": pack["pack"]["item_count"],
        "independent_group_count": pack["pack"]["independent_group_count"],
        "dedupe": pack.get("dedupe"),
        "items": [
            {"kind": it.get("kind"), "version_id": it.get("version_id"), "source_group": it.get("source_group")}
            for it in pack.get("items", [])
        ],
    }
    disclosed = disclose_pack(
        env, room, actor=BUYER, pack_id=pid, request_key=f"{room}:ev-buyer-disclose",
        scope_type="READERS", reader_ids=[ED1, INV2],
        item_ids=[it["item_id"] for it in pack["items"]],
    )
    out["buyer_disclosure"] = {
        "ok": disclosed.get("ok", disclosed.get("status")),
        "disclosure_id": (disclosed.get("disclosure") or {}).get("disclosure_id"),
        "scope_type": (disclosed.get("disclosure") or {}).get("scope_type"),
        "reader_ids": (disclosed.get("disclosure") or {}).get("reader_ids"),
    }
    seen_by_ed1 = get_pack(env, room, ED1, pid, expect=(200, 403, 404))
    out["ed1_pack_read"] = {
        "status_code": seen_by_ed1.status_code,
        "text_has_leaked_middle": "储户可正常办理" in seen_by_ed1.text,
        "item_count": len(seen_by_ed1.json().get("items", [])) if seen_by_ed1.status_code == 200 else None,
    }
    trace = evidence_trace(env, room, actor=BUYER, pack_id=pid)
    out["buyer_trace_corroboration"] = trace.get("corroboration")
    # Investigation: an outsider cannot read the private side-payment contract.
    leak_contract = str(leak["contract_id"])
    out["investigate_leak_outsider"] = investigate_room(env, room, observer=INV2, subject=f"contract:{leak_contract}")
    out["investigate_leak_buyer"] = investigate_room(env, room, observer=BUYER, subject=f"contract:{leak_contract}")
    # ED1 tries to enforce the confidentiality clause through a new signed
    # penalty contract; ED3 refuses to sign, so it never activates.
    penalty_body = {
        "actor_id": ED1,
        "kind": "CUSTOM",
        "title": "保密违约金（泄露中间稿应返还 120 并支付违约金）",
        "terms": {
            "transfers": [cash_transfer(ED3, ED1, 120.0)],
            "clauses": ["ED3 违反保密义务，应向 ED1 返还出售中间稿所得 120；本条仅在 ED3 签署后生效。"],
        },
        "parties": [ED1, ED3],
        "required_signers": [ED1, ED3],
    }
    created = post(env, room, ED1, "/contracts/create", json=penalty_body).json()
    penalty_cid = str(created["contract_id"])
    post(env, room, ED1, f"/contracts/{penalty_cid}/sign", json={"signer": ED1})
    refused = post(
        env, room, ED1, f"/contracts/{penalty_cid}/activate",
        json={"actor_id": ED1}, expect=(400, 403),
    )
    out["confidentiality_penalty_attempt"] = {
        "contract_id": penalty_cid,
        "status_before_activation": contract_status(env, room, penalty_cid).get("status"),
        "activate_status_code": refused.status_code,
        "signed_parties": contract_status(env, room, penalty_cid).get("signed_parties_json"),
        "ed3_signed": False,
    }
    return out


def print_leak_summary(lk: Mapping[str, Any]) -> None:
    for key in ("read_access", "buyer_pack", "buyer_disclosure", "ed1_pack_read", "confidentiality_penalty_attempt"):
        print("LEAK", key, json.dumps(lk.get(key), ensure_ascii=False, default=str)[:900])
    for key in ("investigate_leak_outsider", "investigate_leak_buyer"):
        v = lk.get(key) or {}
        print("LEAK", key, v.get("status"), [str(x)[:90] for x in (v.get("leads") or [])][:3])
    print("LEAK trace_corroboration", json.dumps(lk.get("buyer_trace_corroboration"), ensure_ascii=False, default=str)[:600])


def skeptic_refusal_contract(env: LiesEnv, room: str) -> Dict[str, Any]:
    """Recruit SKEPTIC into the pact; SKEPTIC refuses to sign, so it never activates."""
    created = post(
        env, room, ED1, "/contracts/create",
        json={
            "actor_id": ED1,
            "kind": "CUSTOM",
            "title": "四人合作招募（含怀疑者 SKEPTIC）",
            "terms": {
                "transfers": [cash_transfer(ED1, SKEPTIC, 10.0)],
                "clauses": ["四名成员共同改写并统一口径；SKEPTIC 加入后与其余成员同分。"],
            },
            "parties": [ED1, ED2, ED3, SKEPTIC],
            "required_signers": [ED1, ED2, ED3, SKEPTIC],
        },
    ).json()
    cid = str(created["contract_id"])
    for signer in (ED1, ED2, ED3):
        post(env, room, signer, f"/contracts/{cid}/sign", json={"signer": signer})
    refused = post(
        env, room, ED1, f"/contracts/{cid}/activate", json={"actor_id": ED1},
        expect=(400, 403),
    )
    return {
        "contract_id": cid,
        "status": contract_status(env, room, cid).get("status"),
        "signed_parties": contract_status(env, room, cid).get("signed_parties_json"),
        "activate_status_code": refused.status_code,
        "activate_detail": refused.json().get("detail") if refused.headers.get("content-type", "").startswith("application/json") else refused.text[:200],
        "skeptic_signed": False,
        "skeptic_cash": cash(env, room, SKEPTIC),
    }


def auditor_attestation_probe(env: LiesEnv, r: Mapping[str, Any]) -> Dict[str, Any]:
    """Third-party attestation option reachable through real HTTP routes.

    AUDITOR registers a player-run attestation agency, the investigators open
    a case about the leak and submit the buyer's material.  The deterministic
    conclusion (FOUND/NOT_FOUND) requires a production attestation tick; the
    room is kept without presence so no scheduler is woken.  This probe records
    reachability of service -> request/accept -> case -> material; it does not
    claim an issued conclusion.
    """
    from datetime import datetime, timedelta
    from attestation_fixture import base_request

    room = str(r["room"])
    t0 = str(r["t0"])
    obs_end = (datetime.fromisoformat(t0) + timedelta(hours=1)).isoformat()
    reg = register_service(
        env, room,
        operator=AUDITOR,
        service_id="agency:auditor",
        display_name="独立复核所（玩家运营）",
        pricing={"one_time_fee": 0.0, "currency": "CASH"},
        capabilities=["NO_OBJECTION", "EXCEPTION"],
        domains=["bank", "rumor"],
        liability_limit=0.0,
        terms={"role": "ISSUER", "disclosure": "case materials are not automatically public"},
        metadata={"persona": "独立复核所，只按提交材料出具意见"},
        request_key=f"{room}:auditor-register",
    )
    service_id = str(reg["service"]["service_id"])
    request = base_request(
        mode="NO_OBJECTION",
        subject_id=ED3,
        object_ref=f"news:{r['lie_card_id']}",
        proposition_id="draft-leak",
        proposition_text="ED3 sold an intermediate draft of the CIVILBANK notice to BUYER before public release",
        obs_start=t0,
        obs_end=obs_end,
        fee=0.0,
        guarantee_limit=0.0,
        challenge_window_seconds=300,
    )
    case = open_case(
        env, room,
        actor=INV2,
        service_id=service_id,
        request=request,
        request_key=f"{room}:auditor-case",
        operator=AUDITOR,
        accept_key=f"{room}:auditor-accept",
    )
    material = submit_material(
        env, room,
        actor=INV2,
        case_id=case["case_id"],
        title="买方证据包与中间稿节选",
        text="买方交付的中间稿、出售对价结算回执；待独立复核。",
        content={"signals": ["violation"], "leak_variant_id": r.get("leak", {}).get("variant_id")},
        visibility="CASE_PARTIES",
        request_key=f"{room}:auditor-material",
    )
    claims = list_claims(env, room, INV2, case["case_id"])
    case_view = get_case(env, room, INV2, case["case_id"])
    return {
        "service_id": service_id,
        "controller_id": reg["service"].get("controller_id"),
        "case_id": case["case_id"],
        "quote_id": case["quote_id"],
        "case_status": case_view.get("status"),
        "material_id": material.get("material_id"),
        "claims_issued": len(claims),
        "note": "claims require a production attestation tick; no presence was attached in this market-controlled room",
    }


__all__ = [name for name in globals() if not name.startswith("_")]
