"""Directional runner value objects.

Split out of directional_runner.py to keep that module within the 500-line
quality limit.
"""

import math
from dataclasses import dataclass
from typing import Optional

from directional_regime import DirectionalAction


@dataclass(frozen=True)
class DirectionalRiskSnapshot:
    directional_equity_usdt: float
    daily_remaining_usdt: float
    portfolio_remaining_usdt: float
    remaining_allocation_usdt: float
    venue_available_usdt: Optional[float] = None


@dataclass(frozen=True)
class DirectionalMarketConstraints:
    cost_per_unit_usdt: float
    contract_multiplier: float
    quantity_step: float
    minimum_quantity: float
    minimum_notional_usdt: float
    base_quantity_step: float = None
    base_minimum_quantity: float = None
    price_tick_size: float = None


@dataclass(frozen=True)
class DirectionalRunnerConfig:
    risk_pct: float
    max_trade_risk_usdt: float
    futures_margin_buffer_pct: float = 10.0
    # Minimum venues that must agree on the same signal before entry. Two is
    # the cross-venue confirmation default; one allows single-venue execution
    # when only one CEX is reachable.
    min_venues: int = 2

    def __post_init__(self):
        if not math.isfinite(self.risk_pct) or not 0 < self.risk_pct <= 1:
            raise ValueError("directional risk_pct must be finite and in (0, 1]")
        if not math.isfinite(self.max_trade_risk_usdt) or self.max_trade_risk_usdt <= 0:
            raise ValueError("max_trade_risk_usdt must be finite and > 0")
        if not math.isfinite(self.futures_margin_buffer_pct) or not 0 < self.futures_margin_buffer_pct <= 100:
            raise ValueError("futures_margin_buffer_pct must be finite and in (0, 100]")
        if not isinstance(self.min_venues, int) or isinstance(self.min_venues, bool) or self.min_venues < 1:
            raise ValueError("min_venues must be an integer >= 1")


def directional_signal_id(action: DirectionalAction, symbol: str, timestamp_ms: int) -> str:
    """Return one strategy signal identity shared by every candidate venue."""
    base_asset = str(symbol).split("/", 1)[0].split(":", 1)[0].strip().upper()
    if not base_asset:
        raise ValueError("directional signal identity requires a base asset")
    return f"directional_v1:{action.value.lower()}:{base_asset}:{int(timestamp_ms)}"
