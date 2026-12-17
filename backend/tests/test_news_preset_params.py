from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.domain.assets import profile as profile_module
from ifrontier.infra.sqlite import securities as securities_module
from ifrontier.services.news import NewsService
from ifrontier.services.news_intelligence import NewsIntelligenceEngine
from ifrontier.services import news_tick as news_tick_module
from ifrontier.services.news_tick import NewsTickEngine


def test_preset_params_include_balanced_direction_weights() -> None:
    svc = NewsService.__new__(NewsService)
    rumor = svc.get_preset_news_params(kind="RUMOR")
    major = svc.get_preset_news_params(kind="MAJOR_EVENT")
    peace = svc.get_preset_news_params(kind="WORLD_EVENT", theme="PEACE_DIVIDEND")

    # Presets now return blueprint-driven parameters with balanced direction
    # weights for every kind, including themed WORLD_EVENTs.  The old
    # ``market_bias`` theme override was removed in favour of per-sector
    # impact_map selection in news_tick (PEACE_DIVIDEND favours FINANCE /
    # CONSUMER / LOGISTICS there); ``theme`` remains accepted for callers.
    for params in (rumor, major, peace):
        weights = params.get("direction_weights") or {}
        assert {"UP", "DOWN", "STABLE"} <= set(weights)
        assert abs(float(weights["UP"]) - float(weights["DOWN"])) <= 0.02
        assert abs(sum(float(weights[key]) for key in ("UP", "DOWN", "STABLE")) - 1.0) <= 0.02


def test_peace_dividend_theme_keeps_positive_sector_bias(monkeypatch) -> None:
    """PEACE_DIVIDEND's positive bias now lives in news_tick's sector impact_map.

    The old preset ``market_bias`` theme override was removed; the periodic
    WORLD_EVENT spawn is the production path that still encodes the theme's
    bullish/bearish sectors.
    """
    sectors = {
        "CIVILBANK": "FINANCE",
        "FOODMART": "CONSUMER",
        "ORBIT_LOG": "LOGISTICS",
        "MARS_GEN": "MILITARY",
        "BLUEGOLD": "ENERGY",
        "NEURALINK": "TECH",
    }
    securities = [SimpleNamespace(symbol=symbol) for symbol in sectors]
    monkeypatch.setattr(securities_module, "list_securities", lambda **kwargs: securities)
    monkeypatch.setattr(
        profile_module,
        "get_profile",
        lambda symbol: SimpleNamespace(sector=sectors[symbol]),
    )

    class _FakeRandom:
        def choice(self, seq):
            return "WORLD_EVENT"

        def choices(self, seq, weights=None, k=1):
            return ["PEACE_DIVIDEND"]

        def randint(self, a, b):
            return a

        def sample(self, seq, k):
            return list(seq)[:k]

    monkeypatch.setattr(news_tick_module, "py_random", _FakeRandom())

    captured: dict = {}

    def _fake_start_chain(**kwargs):
        captured.update(kwargs)
        marker = SimpleNamespace(model_dump=lambda mode="json": {"stub": True})
        return {"card_created_event": marker, "chain_started_event": marker}

    now = datetime(2026, 1, 2, 12, 0, 0, tzinfo=timezone.utc)
    engine = NewsTickEngine.__new__(NewsTickEngine)
    engine._news = SimpleNamespace(
        get_preset_news_params=lambda **kwargs: {
            "direction_weights": {"UP": 0.48, "DOWN": 0.48, "STABLE": 0.04}
        }
    )
    engine._event_store = MagicMock()
    engine._commonbot_emergency_runner = MagicMock()
    engine._small_news_interval_seconds = 60
    engine._chain_interval_seconds = 600
    engine._last_small_news_at = now
    engine._last_chain_at = now - timedelta(seconds=600)
    engine.start_chain = _fake_start_chain

    asyncio.run(engine._periodic_spawn(now=now))

    extra_truth = captured.get("extra_truth") or {}
    assert captured.get("kind") == "WORLD_EVENT"
    assert extra_truth.get("theme") == "PEACE_DIVIDEND"
    assert extra_truth.get("impact_map") == {
        "CIVILBANK": "UP",
        "FOODMART": "UP",
        "ORBIT_LOG": "UP",
        "MARS_GEN": "DOWN",
        "BLUEGOLD": "DOWN",
    }


def test_news_intelligence_prefers_truth_payload_overrides() -> None:
    engine = NewsIntelligenceEngine()
    signal = engine.build_signal(
        variant_id="v-override-1",
        news_text="policy uplift",
        symbols=["CIVILBANK"],
        truth_payload={
            "kind": "ANALYST_REPORT",
            "direction": "UP",
            "ttl_seconds": 9999,
            "intensity": 0.77,
            "reliability_prior": 0.81,
            "deception_risk": 0.11,
            "market_bias": 0.07,
        },
        author_id="system",
        mutation_depth=0,
        force=False,
    )

    assert signal.ttl_seconds == 9999
    assert abs(signal.intensity - 0.77) < 1e-9
    assert abs(signal.reliability_prior - 0.81) < 1e-9
    assert abs(signal.deception_risk - 0.11) < 1e-9
    assert abs(signal.market_bias - 0.07) < 1e-9
