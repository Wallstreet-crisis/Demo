from __future__ import annotations

import importlib
import sys
from pathlib import Path
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


@pytest.fixture
def real_llm_path():
    """Run against the real commonbot decision path, not a process-level stub.

    Offline integration runs install ``commonbot._llm_decide_from_news =
    lambda **kw: None`` before pytest starts.  These tests verify the LLM
    decision path itself, so reload the module for the duration of the test and
    put the offline substitute back afterwards (the reload keeps the same
    module object, so existing imports keep working).
    """
    from ifrontier.services import commonbot as module

    offline = module._llm_decide_from_news
    importlib.reload(module)
    module._LLM_ANALYSIS_CACHE.clear()
    module._LLM_CALL_WINDOW.clear()
    try:
        yield module
    finally:
        module._llm_decide_from_news = offline
        module._LLM_ANALYSIS_CACHE.clear()
        module._LLM_CALL_WINDOW.clear()


def test_commonbot_fallback_without_openrouter_key(
    monkeypatch: pytest.MonkeyPatch, real_llm_path
) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("IF_OPENROUTER_API_KEY", raising=False)
    from ifrontier.services import app_settings

    # A developer's stored runtime config must not leak a key into this case.
    monkeypatch.setattr(app_settings, "load_secure_llm_config", lambda: {})

    decision, trade = real_llm_path.run_commonbot_for_earnings(
        symbol="BLUEGOLD",
        visual_truth="PROFIT",
        price_series=[10.0, 10.5],
        bot_id="commonbot:test",
        correlation_id=uuid4(),
        news_text="headline: bluegold earnings beat expectations",
        use_llm=True,
        llm_policy={"force_level": "HARD"},
    )

    from ifrontier.domain.events.types import EventType

    decision_type = getattr(decision.event_type, "value", None)
    if decision_type is None:
        decision_type = str(decision.event_type)
    assert decision_type in {
        "ai.commonbot.decision",
        "EventType.AI_COMMONBOT_DECISION",
        EventType.AI_COMMONBOT_DECISION.value,
    }
    if trade is not None:
        trade_type = getattr(trade.event_type, "value", None)
        if trade_type is None:
            trade_type = str(trade.event_type)
        assert trade_type in {
            "trade.intent_submitted",
            "EventType.TRADE_INTENT_SUBMITTED",
            EventType.TRADE_INTENT_SUBMITTED.value,
        }


def test_commonbot_llm_parses_openrouter_response(
    monkeypatch: pytest.MonkeyPatch, real_llm_path
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setenv("OPENROUTER_MODEL", "google/gemini-2.5-flash")
    # This path is now behind the LLM policy gate: force it so the request
    # actually reaches the provider client; the fixture starts from a clean
    # cache/rate window so another test cannot satisfy the call from cache.

    # mock urllib.request.urlopen used in OpenRouterClient
    import io
    from urllib import request as ureq

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def read(self):
            return (
                '{"choices":[{"message":{"content":"{\\"action\\":\\"BUY\\",\\"confidence\\":0.8,\\"w_visual\\":0.6,\\"w_text\\":0.3,\\"w_trend\\":0.1}"}}]}'
            ).encode("utf-8")

    def _fake_urlopen(req, timeout=0):
        return _FakeResp()

    monkeypatch.setattr(ureq, "urlopen", _fake_urlopen)

    decision, trade = real_llm_path.run_commonbot_for_earnings(
        symbol="BLUEGOLD",
        visual_truth="PROFIT",
        price_series=[10.0, 10.5],
        bot_id="commonbot:test",
        correlation_id=uuid4(),
        news_text="headline: bluegold earnings beat expectations",
        use_llm=True,
        llm_policy={"force_level": "HARD"},
    )

    payload = decision.payload or {}
    assert str(payload.get("action")) == "BUY"
    assert float(payload.get("confidence")) == 0.8
    assert float(payload.get("w_text")) == 0.3
    assert trade is not None
