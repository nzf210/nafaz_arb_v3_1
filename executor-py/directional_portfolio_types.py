"""Configuration and state value objects for the portfolio backtester."""

from dataclasses import dataclass
import math
from typing import Optional, Sequence

from directional_backtest import BacktestBar, BacktestSignal


@dataclass(frozen=True)
class PortfolioBacktestConfig:
    initial_equity_usdt: float
    risk_pct: float
    max_trade_risk_usdt: float
    max_daily_loss_usdt: float
    fee_pct_per_side: float
    slippage_pct_per_side: float
    quantity_step: float
    minimum_quantity: float
    minimum_notional_usdt: float
    trailing_buffer_atr: float
    funding_buffer_pct: float
    allocation_cap_usdt: float = 50.0
    tp1_fraction: Optional[float] = None
    max_holding_bars: Optional[int] = None
    profit_lock_ratio: float = 0.25
    spread_pct_per_side: float = 0.0
    max_open_positions: int = 3
    max_entries_per_day: int = 8
    min_seconds_between_entries: float = 300.0
    symbol_cooldown_seconds: float = 1800.0
    symbol_emergency_cooldown_seconds: float = 14400.0

    def __post_init__(self):
        finite = (
            self.initial_equity_usdt, self.risk_pct, self.max_trade_risk_usdt,
            self.max_daily_loss_usdt, self.allocation_cap_usdt,
            self.fee_pct_per_side, self.slippage_pct_per_side,
            self.funding_buffer_pct, self.quantity_step, self.minimum_quantity,
            self.minimum_notional_usdt, self.trailing_buffer_atr,
            self.profit_lock_ratio, self.spread_pct_per_side,
            self.min_seconds_between_entries, self.symbol_cooldown_seconds,
            self.symbol_emergency_cooldown_seconds,
        )
        if not all(math.isfinite(value) for value in finite):
            raise ValueError("portfolio backtest configuration must be finite")
        if (
            self.initial_equity_usdt <= 0 or not 0 < self.risk_pct <= 1
            or min(self.max_trade_risk_usdt, self.max_daily_loss_usdt,
                   self.allocation_cap_usdt, self.quantity_step,
                   self.trailing_buffer_atr) <= 0
            or min(self.fee_pct_per_side, self.slippage_pct_per_side,
                   self.funding_buffer_pct, self.spread_pct_per_side,
                   self.minimum_quantity, self.minimum_notional_usdt) < 0
            or not 0 <= self.profit_lock_ratio <= 1
            or self.max_open_positions < 1 or self.max_entries_per_day < 1
            or self.min_seconds_between_entries < 0
            or self.symbol_cooldown_seconds < 0
            or self.symbol_emergency_cooldown_seconds < self.symbol_cooldown_seconds
            or (self.max_holding_bars is not None and self.max_holding_bars < 1)
        ):
            raise ValueError("portfolio backtest configuration contains invalid limits")
        if self.tp1_fraction is not None and not 0 < self.tp1_fraction < 1:
            raise ValueError("tp1_fraction must be in (0, 1)")


@dataclass
class OpenPosition:
    signal: BacktestSignal
    bars: Sequence[BacktestBar]
    side: str
    entry_timestamp_ms: int
    entry_price: float
    initial_quantity: float
    quantity: float
    remaining: float
    stop: float
    gross: float = 0.0
    fees: float = 0.0
    funding: float = 0.0
    tp1_hit: bool = False
    trailing_active: bool = False
    exit_price: float = 0.0
    exit_reason: str = "end_of_data"
    exit_timestamp_ms: int = 0
    bars_held: int = 0
    risk_budget_usdt: float = 0.0
    current_bar: Optional[BacktestBar] = None


@dataclass
class PendingEntry:
    signal: BacktestSignal
    side: str
    bars: Sequence[BacktestBar]
    entry_timestamp_ms: int
    entry_price: float
    quantity: float
    risk_budget_usdt: float
    day_key: str
