"""Design 28 / B: Agent public/private context cost audit (read-only).

The hosting-agent file is user WIP; this audit does NOT modify it.  It captures
the real prompt sent by ``UserHostingAgent.tick`` to a fake LLM and measures
what public/private data and how many characters/tokens a hosted agent sends.
"""
from __future__ import annotations

import json
import random
from types import SimpleNamespace

import pytest

from news_time_legacy import assert_timing_mode
from news_time_support import t, timed_news_room

from ifrontier.infra.sqlite import hosting as hosting_db
from ifrontier.infra.sqlite import news as news_db
from ifrontier.services import news_reader_context
from ifrontier.services.user_hosting_agent import UserHostingAgent


class _FakeLlm:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def chat_completions(self, *, system: str, user: str, **kwargs):
        self.calls.append({"system": system, "user": user, "kwargs": kwargs})
        return {"choices": [{"message": {"content": json.dumps({"tool_calls": []}, ensure_ascii=False)}}]}


class _FakeFacade:
    def __init__(self, *, public_count: int = 10, private_count: int = 10, content_len: int = 600) -> None:
        self.public_count = public_count
        self.private_count = private_count
        self.content_len = content_len

    def _content(self, prefix: str, i: int) -> str:
        base = f"{prefix}-{i}:"
        return base + "X" * max(0, self.content_len - len(base))

    def get_account_snapshot(self):
        return SimpleNamespace(cash=100_000.0, positions={"BLUEGOLD": 100.0})

    def get_account_valuation(self):
        return SimpleNamespace(cash=100_000.0, equity_value=15_000.0, total_value=115_000.0, prices={"BLUEGOLD": 150.0})

    def list_market_active_symbols(self, limit: int = 12):
        return ["BLUEGOLD"]

    def get_market_quote(self, *, symbol: str):
        return SimpleNamespace(
            symbol=symbol, last_price=150.0, prev_price=149.0, change_pct=0.67, ma_5=148.0, ma_20=145.0, vol_20=1000.0
        )

    def get_recent_public_messages(self, limit: int = 10):
        return [
            SimpleNamespace(
                thread_id=f"pub-{i}",
                message_type="CHAT",
                content=self._content("PUBLIC", i),
                created_at="2026-12-17T09:00:00+00:00",
                payload={"sender_display": f"pub-sender-{i}"},
            )
            for i in range(min(self.public_count, int(limit)))
        ]

    def get_recent_private_messages(self, limit: int = 10):
        return [
            SimpleNamespace(
                thread_id=f"priv-{i}",
                sender_id=f"user:private-{i}",
                content=self._content("PRIVATE", i),
                created_at="2026-12-17T09:00:00+00:00",
            )
            for i in range(min(self.private_count, int(limit)))
        ]

    def list_my_contracts(self, limit: int = 10):
        return [{"contract_id": "c-1", "status": "ACTIVE"}]

    def get_recent_trades(self, *, symbol: str, limit: int = 5):
        return [SimpleNamespace(price=150.0, quantity=10.0, occurred_at="2026-12-17T08:59:00+00:00")]


def _prepare_news(h, count: int = 6, text_len: int = 600):
    variants = []
    for i in range(count):
        _card, variant = h.create_material(
            actor="host",
            at=t(0),
            symbol="BLUEGOLD",
            text=f"NEWS-{i}:" + "N" * max(0, text_len - len(f"NEWS-{i}:")),
            direction="UP",
        )
        h.deliver(variant, "user:alice", at=t(0), from_actor="host", reason="PRIVATE_SHARE")
        variants.append(variant)
    return variants


def test_hosted_agent_prompt_cost_and_public_private_boundary(timed_news_room, monkeypatch):
    assert_timing_mode("timed")
    monkeypatch.setenv("IF_NEWS_NATURAL_FORWARD_PROBABILITY", "0")
    random.seed(20261219)
    h = timed_news_room(
        "agent-context-cost",
        players={"alice": 100_000.0, "bob": 100_000.0, "host": 100_000.0},
        clock=t(0),
    )
    _prepare_news(h, count=6, text_len=600)
    # One unreceived news item for another user must never enter alice's prompt.
    _card, bob_only = h.create_material(
        actor="host", at=t(0), symbol="BLUEGOLD", text="BOB-SECRET-NEWS:" + "Z" * 300, direction="DOWN"
    )
    h.deliver(bob_only, "user:bob", at=t(0), from_actor="host", reason="PRIVATE_SHARE")
    fake_llm = _FakeLlm()
    from ifrontier.infra.llm.client import LlmClient

    monkeypatch.setattr(LlmClient, "for_task", staticmethod(lambda **kwargs: fake_llm))
    with h.env.room_scope(h.room):
        hosting_db.init_hosting_schema()
        agent = UserHostingAgent(user_id="user:alice", facade=_FakeFacade())
        out = agent.tick()
    assert out is not None
    assert len(fake_llm.calls) == 1, "fake LLM should receive exactly one observation prompt"
    system = fake_llm.calls[0]["system"]
    user = fake_llm.calls[0]["user"]
    prompt_chars = len(system) + len(user)
    prompt_tokens = news_reader_context.estimate_tokens(system) + news_reader_context.estimate_tokens(user)
    # Cost audit findings (current WIP behavior):
    assert user.count("PUBLIC-") == 10
    assert user.count("PRIVATE-") == 10
    assert user.count("NEWS-") == 5  # inbox news limited to 5
    assert len(user) > 10_000, f"unexpectedly small hosted-agent prompt: {len(user)} chars"
    assert "BOB-SECRET-NEWS" not in user and "BOB-SECRET-NEWS" not in system
    # Private messages are the user's own capability-view; no hidden world truth
    # or other users' private threads are injected.
    assert "PRIVATE-0" in user
    print(
        "AGENT_CONTEXT_AUDIT",
        json.dumps(
            {
                "system_chars": len(system),
                "user_chars": len(user),
                "total_chars": prompt_chars,
                "estimated_tokens": prompt_tokens,
                "public_messages_in_prompt": user.count("PUBLIC-"),
                "private_messages_in_prompt": user.count("PRIVATE-"),
                "inbox_news_in_prompt": user.count("NEWS-"),
                "unreceived_leak": "BOB-SECRET-NEWS" in user,
            },
            ensure_ascii=False,
        ),
    )
    # Reader-context comparison: the bot reader context is explicitly bounded
    # (<=400 tokens), whereas the hosted-agent observation prompt has no token
    # budget and includes full message/news text (audit finding, see 14).
    ctx = news_reader_context.build_reader_context("bot:ret:1", now=t(0))
    assert ctx["tokens_used"] <= ctx["token_budget"] == 400
    print(
        "READER_CONTEXT_AUDIT",
        json.dumps(
            {
                "tokens_used": ctx["tokens_used"],
                "token_budget": ctx["token_budget"],
                "selected_groups": len(ctx.get("groups") or []),
                "materials": len(ctx.get("materials") or []),
            },
            ensure_ascii=False,
        ),
    )
