"""Hybrid directional risk budget calculation and shared group-budget accounting."""

from dataclasses import dataclass
import math
from typing import Iterable


@dataclass(frozen=True)
class RiskBudget:
    trade_risk_usdt: float
    equity_risk_usdt: float
    trade_cap_usdt: float
    daily_remaining_usdt: float
    portfolio_remaining_usdt: float


def calculate_risk_budget(
    directional_equity_usdt: float,
    risk_pct: float,
    max_trade_risk_usdt: float,
    daily_remaining_usdt: float,
    portfolio_remaining_usdt: float,
) -> RiskBudget:
    values = (
        directional_equity_usdt,
        risk_pct,
        max_trade_risk_usdt,
        daily_remaining_usdt,
        portfolio_remaining_usdt,
    )
    if not all(math.isfinite(v) for v in values):
        raise ValueError("risk inputs must be finite")
    if directional_equity_usdt <= 0 or not 0 < risk_pct <= 1 or max_trade_risk_usdt <= 0:
        raise ValueError("equity, risk percentage, and trade cap are invalid")
    if daily_remaining_usdt < 0 or portfolio_remaining_usdt < 0:
        raise ValueError("remaining risk limits cannot be negative")
    equity_risk = directional_equity_usdt * risk_pct
    trade_risk = min(
        equity_risk,
        max_trade_risk_usdt,
        daily_remaining_usdt,
        portfolio_remaining_usdt,
    )
    return RiskBudget(
        trade_risk_usdt=trade_risk,
        equity_risk_usdt=equity_risk,
        trade_cap_usdt=max_trade_risk_usdt,
        daily_remaining_usdt=daily_remaining_usdt,
        portfolio_remaining_usdt=portfolio_remaining_usdt,
    )


def remaining_shared_risk_budget(
    group_budget_usdt: float, reserved_child_risks_usdt: Iterable[float]
) -> float:
    if not math.isfinite(group_budget_usdt) or group_budget_usdt < 0:
        raise ValueError("group risk budget must be finite and >= 0")
    reserved = list(reserved_child_risks_usdt)
    if any(not math.isfinite(v) or v < 0 for v in reserved):
        raise ValueError("reserved child risks must be finite and >= 0")
    return max(0.0, group_budget_usdt - sum(reserved))



class DirectionalRiskManager:
    """Thin coordinator for atomic shared-risk and portfolio-allocation reservations."""

    def __init__(self, db_store):
        self.db_store = db_store

    def reserve_position(
        self,
        position_id: str,
        risk_group_id: str,
        group_budget_usdt: float,
        risk_amount_usdt: float,
        notional_usdt: float,
    ) -> bool:
        return self.db_store.reserve_directional_budget(
            position_id=position_id,
            risk_group_id=risk_group_id,
            group_budget_usdt=group_budget_usdt,
            risk_amount_usdt=risk_amount_usdt,
            notional_usdt=notional_usdt,
        )

    def release_position(self, position_id: str) -> bool:
        return self.db_store.release_directional_budget(position_id)

    def state(self, risk_group_id: str):
        return self.db_store.directional_budget_state(risk_group_id)
