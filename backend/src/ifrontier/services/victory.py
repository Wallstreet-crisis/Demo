from __future__ import annotations

import enum
import math
from typing import Any
from ifrontier.infra.sqlite.ledger import get_snapshot, AccountSnapshot
from ifrontier.infra.sqlite.market import get_last_price
from ifrontier.infra.sqlite.db import get_connection


# 破产阈值
BANKRUPTCY_THRESHOLD = 2720.0
# 复活线：为破产状态提供一个滞回区间，避免在阈值附近来回抖动。
BANKRUPTCY_REVIVAL_THRESHOLD = 3000.0

class PlayerStatus(str, enum.Enum):
    ACTIVE = "ACTIVE"
    BANKRUPT = "BANKRUPT"
    WINNER = "WINNER"
    SPECTATOR = "SPECTATOR"
    RETIRED = "RETIRED"  # 中产阶级的退休状态

class VictoryConditionType(str, enum.Enum):
    TIME_LIMIT = "TIME_LIMIT"
    ULTIMATE_OWNER = "ULTIMATE_OWNER"
    MASS_BANKRUPTCY = "MASS_BANKRUPTCY"
    MM_DOMINATION = "MM_DOMINATION"
    SELF_MADE = "SELF_MADE"          # 平民胜利
    FINANCIAL_FREEDOM = "FINANCIAL_FREEDOM" # 中产胜利
    PHILOSOPHER = "PHILOSOPHER"      # 精英黑色幽默胜利

class VictoryService:
    """兼容旧调用方。当前版本仅处理破产观战和恢复，不判定胜利。"""

    @staticmethod
    def _valuation(snap: AccountSnapshot) -> float:
        total = float(snap.cash)
        for symbol, qty in snap.positions.items():
            if qty <= 0:
                continue
            price = get_last_price(symbol)
            if price is None:
                raise ValueError(f"Missing valuation price for {symbol}")
            total += qty * price
        if not math.isfinite(total):
            raise ValueError("Invalid account valuation")
        return total

    def compute_total_valuation(self, account_id: str) -> float:
        return self._valuation(get_snapshot(account_id))

    def update_player_settlement(self, account_id: str) -> dict[str, Any]:
        snap = get_snapshot(account_id)
        total = self._valuation(snap)
        previous = str(snap.status).strip().upper()
        message = ""
        if previous == PlayerStatus.SPECTATOR:
            status = PlayerStatus.SPECTATOR
        elif previous == PlayerStatus.BANKRUPT:
            if total >= BANKRUPTCY_REVIVAL_THRESHOLD:
                status = PlayerStatus.ACTIVE
                message = "资产已回升，破产封锁解除。你重新获得了操作权。"
            else:
                status = PlayerStatus.BANKRUPT
                message = "资产仍低于恢复线。你继续处于观战模式。"
        elif total <= BANKRUPTCY_THRESHOLD:
            status = PlayerStatus.BANKRUPT
            message = "资产已触及生存线，你暂时只能观战。"
        else:
            # WINNER 和 RETIRED 是旧版本自动授予的状态。
            status = PlayerStatus.ACTIVE

        conn = get_connection()
        with conn:
            conn.execute(
                "UPDATE accounts SET total_valuation = ?, status = ? WHERE account_id = ?",
                (total, status.value, snap.account_id),
            )
        return {"status": status.value, "achievement": None,
                "message": message, "valuation": total}

    def check_global_victory(self, settings: dict[str, Any]) -> None:
        """保留旧接口。胜利条件待讨论，任何设置都不产生胜者。"""
        return None
