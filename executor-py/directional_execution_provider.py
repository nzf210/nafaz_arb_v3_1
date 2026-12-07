"""CCXT-backed 5M urgency and order-book execution-plan provider."""

from dataclasses import dataclass
import time
from typing import Any, Optional

from directional_execution import ExecutionConfig, ExecutionPlan, choose_execution_plan, execution_book_for_side
from directional_execution_5m import ExecutionUrgency, ExecutionUrgencyConfig, calculate_5m_execution_urgency
from directional_indicators import normalize_closed_ohlcv, validate_closed_candle_freshness


@dataclass(frozen=True)
class ExecutionOptimizationResult:
    plan: ExecutionPlan
    urgency: Optional[ExecutionUrgency]
    spread_pct: float = 0.0
    estimated_slippage_pct: float = 0.0
    available_depth_quote_usdt: float = 0.0
    estimated_execution_price: float = 0.0


class CCXTExecutionOptimizer:
    def __init__(self, exchange: Any, urgency_config: ExecutionUrgencyConfig,
                 execution_config: ExecutionConfig, orderbook_limit: int = 20,
                 candle_limit_5m: int = 30,
                 max_candle_staleness_intervals: Optional[float] = None,
                 clock_ms=None):
        if orderbook_limit < 1 or candle_limit_5m < urgency_config.volume_lookback + 2:
            raise ValueError("execution market-data limits are insufficient")
        self.exchange = exchange
        self.urgency_config = urgency_config
        self.execution_config = execution_config
        self.orderbook_limit = orderbook_limit
        self.candle_limit_5m = candle_limit_5m
        self.max_candle_staleness_intervals = max_candle_staleness_intervals
        self.clock_ms = clock_ms or (lambda: int(time.time() * 1000))

    def plan(self, symbol: str, side: str, quantity: float,
             entry_reference_price: float) -> ExecutionOptimizationResult:
        direction = side.strip().upper()
        try:
            raw = self.exchange.fetch_ohlcv(symbol, timeframe="5m", limit=self.candle_limit_5m)
            drop_forming = not getattr(self.exchange, "returns_closed_candles", False)
            closed = normalize_closed_ohlcv(raw, drop_forming=drop_forming)
            if self.max_candle_staleness_intervals is not None:
                validate_closed_candle_freshness(
                    closed, 300_000, self.clock_ms(),
                    self.max_candle_staleness_intervals,
                )
            urgency = calculate_5m_execution_urgency(
                closed, direction, entry_reference_price, self.urgency_config
            )
            if not urgency.accepted:
                return ExecutionOptimizationResult(
                    ExecutionPlan(False, "NONE", direction, quantity, None, urgency.reason),
                    urgency,
                )
            orderbook = self.exchange.fetch_order_book(symbol, self.orderbook_limit)
            book = execution_book_for_side(orderbook, direction, quantity)
            execution_config = (
                self.execution_config(symbol, entry_reference_price)
                if callable(self.execution_config) else self.execution_config
            )
            plan = choose_execution_plan(direction, quantity, book, execution_config, urgency.urgency)
            mid = (book.best_bid + book.best_ask) / 2
            spread_pct = (book.best_ask - book.best_bid) / mid * 100
            depth_quote = book.ask_depth * book.best_ask if direction == "BUY" else book.bid_depth * book.best_bid
            estimated_price = mid * (1 + book.estimated_slippage_pct / 100) if direction == "BUY" else mid * (1 - book.estimated_slippage_pct / 100)
            return ExecutionOptimizationResult(plan, urgency, spread_pct, book.estimated_slippage_pct, depth_quote, estimated_price)
        except Exception as exc:
            return ExecutionOptimizationResult(
                ExecutionPlan(False, "NONE", direction, quantity, None, f"execution_data_unavailable:{exc}"),
                None,
            )
