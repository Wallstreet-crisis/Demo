from __future__ import annotations

import math
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.infra.sqlite.ledger import AccountSnapshot
from ifrontier.services import valuation as valuation_module
from ifrontier.services import victory as victory_module
from ifrontier.services.valuation import AccountValuation, value_account, value_snapshot
from ifrontier.services.victory import VictoryService


def _snapshot(
    account_id: str = "acct", cash: float = 100.0, positions: dict | None = None
) -> AccountSnapshot:
    return AccountSnapshot(
        account_id=account_id, cash=cash, positions=dict(positions or {})
    )


def _forbid_connection(monkeypatch: pytest.MonkeyPatch, attempts: list[int]) -> None:
    def _fail():
        attempts.append(1)
        raise AssertionError("database write must not be attempted")

    monkeypatch.setattr(victory_module, "get_connection", _fail)


def test_shared_snapshot_valuation_lists_missing_symbols_and_applies_discount(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    quoted = {"AAA": 10.0, "BBB": 20.0}
    monkeypatch.setattr(
        valuation_module, "get_last_price", lambda symbol: quoted.get(symbol)
    )
    snap = _snapshot(
        cash=50.0,
        positions={"AAA": 2.0, "BBB": 1.0, "MISS_A": 3.0, "MISS_B": 4.0, "ZERO": 0.0},
    )

    result = value_snapshot(snap, discount_factor=0.5)

    assert isinstance(result, AccountValuation)
    assert result.account_id == "acct"
    assert result.cash == 50.0
    assert result.positions == snap.positions
    assert result.discount_factor == 0.5
    assert result.prices == {
        "AAA": 10.0,
        "BBB": 20.0,
        "MISS_A": None,
        "MISS_B": None,
    }
    assert result.missing_prices == ["MISS_A", "MISS_B"]
    assert result.equity_value == pytest.approx((2.0 * 10.0 + 1.0 * 20.0) * 0.5)
    assert result.total_value == pytest.approx(50.0 + 20.0)


def test_value_account_uses_shared_snapshot_valuation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        valuation_module,
        "get_snapshot",
        lambda account_id: _snapshot(positions={"AAA": 1.0}),
    )
    monkeypatch.setattr(valuation_module, "get_last_price", lambda symbol: 25.0)

    result = value_account(account_id="acct", discount_factor=0.8)

    assert result.missing_prices == []
    assert result.prices == {"AAA": 25.0}
    assert result.equity_value == pytest.approx(25.0 * 0.8)
    assert result.total_value == pytest.approx(100.0 + 20.0)


def test_value_account_rejects_negative_discount_before_loading_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _load(account_id: str) -> AccountSnapshot:
        raise AssertionError("snapshot must not be loaded")

    monkeypatch.setattr(valuation_module, "get_snapshot", _load)
    with pytest.raises(ValueError):
        value_account(account_id="acct", discount_factor=-0.01)


@pytest.mark.parametrize(
    "discount",
    [-0.01, float("nan"), float("inf"), float("-inf")],
)
def test_valuation_rejects_negative_and_non_finite_discount(
    monkeypatch: pytest.MonkeyPatch, discount: float
) -> None:
    monkeypatch.setattr(valuation_module, "get_last_price", lambda symbol: 10.0)
    with pytest.raises(ValueError, match="discount_factor"):
        value_snapshot(_snapshot(positions={"AAA": 1.0}), discount_factor=discount)


@pytest.mark.parametrize(
    "quantity",
    [-1.0, float("nan"), float("inf"), float("-inf")],
)
def test_valuation_rejects_invalid_position_quantity(
    monkeypatch: pytest.MonkeyPatch, quantity: float
) -> None:
    monkeypatch.setattr(valuation_module, "get_last_price", lambda symbol: 10.0)
    with pytest.raises(ValueError, match="position quantity"):
        value_snapshot(_snapshot(positions={"AAA": quantity}))


@pytest.mark.parametrize("cash", [float("nan"), float("inf"), float("-inf")])
def test_valuation_rejects_non_finite_cash(
    monkeypatch: pytest.MonkeyPatch, cash: float
) -> None:
    monkeypatch.setattr(valuation_module, "get_last_price", lambda symbol: 10.0)
    with pytest.raises(ValueError, match="cash"):
        value_snapshot(_snapshot(cash=cash))


@pytest.mark.parametrize("price", [float("nan"), float("inf"), float("-inf")])
def test_valuation_rejects_non_finite_price(
    monkeypatch: pytest.MonkeyPatch, price: float
) -> None:
    monkeypatch.setattr(valuation_module, "get_last_price", lambda symbol: price)
    with pytest.raises(ValueError, match="price"):
        value_snapshot(_snapshot(positions={"AAA": 1.0}))


def test_valuation_skips_zero_and_tiny_positions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _prices(symbol: str) -> float:
        raise AssertionError("skipped positions must not be priced")

    monkeypatch.setattr(valuation_module, "get_last_price", _prices)
    result = value_snapshot(_snapshot(positions={"ZERO": 0.0, "TINY": 1e-13}))

    assert result.prices == {}
    assert result.missing_prices == []
    assert result.equity_value == 0.0
    assert result.total_value == 100.0


def test_settlement_reuses_shared_snapshot_valuator() -> None:
    assert victory_module.value_snapshot is valuation_module.value_snapshot


def test_settlement_refuses_write_when_price_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snap = _snapshot(cash=5000.0, positions={"MISSING": 2.0})
    monkeypatch.setattr(victory_module, "get_snapshot", lambda account_id: snap)
    monkeypatch.setattr(valuation_module, "get_last_price", lambda symbol: None)
    attempts: list[int] = []
    _forbid_connection(monkeypatch, attempts)

    with pytest.raises(ValueError, match="Missing valuation price for MISSING"):
        VictoryService().update_player_settlement("acct")
    assert attempts == []


@pytest.mark.parametrize(
    ("cash", "positions"),
    [
        (float("nan"), {}),
        (float("inf"), {}),
        (100.0, {"AAA": -1.0}),
        (100.0, {"AAA": float("nan")}),
        (100.0, {"AAA": float("inf")}),
    ],
)
def test_settlement_refuses_write_for_invalid_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    cash: float,
    positions: dict,
) -> None:
    snap = _snapshot(cash=cash, positions=positions)
    monkeypatch.setattr(victory_module, "get_snapshot", lambda account_id: snap)
    monkeypatch.setattr(valuation_module, "get_last_price", lambda symbol: 10.0)
    attempts: list[int] = []
    _forbid_connection(monkeypatch, attempts)

    with pytest.raises(ValueError):
        VictoryService().update_player_settlement("acct")
    assert attempts == []


def test_settlement_valuation_includes_positions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(valuation_module, "get_last_price", lambda symbol: 15.0)
    snap = _snapshot(cash=100.0, positions={"AAA": 2.0})

    assert VictoryService._valuation(snap) == pytest.approx(130.0)
    assert math.isfinite(VictoryService._valuation(snap))


def test_settlement_compute_refuses_missing_price(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snap = _snapshot(positions={"MISS_A": 1.0, "MISS_B": 2.0})
    monkeypatch.setattr(victory_module, "get_snapshot", lambda account_id: snap)
    monkeypatch.setattr(valuation_module, "get_last_price", lambda symbol: None)

    with pytest.raises(
        ValueError, match="Missing valuation price for MISS_A, MISS_B"
    ):
        VictoryService().compute_total_valuation("acct")


def test_global_victory_still_never_awards_winner() -> None:
    assert VictoryService().check_global_victory({"ultimate_owner_threshold": 0.0}) is None
