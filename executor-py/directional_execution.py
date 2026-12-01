"""5M execution optimization only; this module never chooses trade direction."""

from dataclasses import dataclass
import math
from typing import Optional


@dataclass(frozen=True)
class ExecutionBook:
    best_bid: float
    best_ask: float
    bid_depth: float
    ask_depth: float
    estimated_slippage_pct: float


@dataclass(frozen=True)
class ExecutionConfig:
    max_spread_pct: float
    max_slippage_pct: float
    min_depth_multiple: float
    market_urgency_threshold: float
    tick_size: float
    passive_offset_ticks: int = 0


@dataclass(frozen=True)
class ExecutionPlan:
    accepted: bool
    order_type: str
    side: str
    quantity: float
    limit_price: Optional[float]
    reason: str


def choose_execution_plan(
    side: str,
    quantity: float,
    book: ExecutionBook,
    config: ExecutionConfig,
    urgency: float,
) -> ExecutionPlan:
    direction = side.strip().upper()
    if direction not in ("BUY", "SELL"):
        raise ValueError("execution side must be BUY or SELL")
    values = (
        quantity, book.best_bid, book.best_ask, book.bid_depth, book.ask_depth,
        book.estimated_slippage_pct, config.max_spread_pct, config.max_slippage_pct,
        config.min_depth_multiple, config.market_urgency_threshold,
        config.tick_size, urgency,
    )
    if not all(math.isfinite(v) for v in values):
        raise ValueError("execution inputs must be finite")
    if (
        quantity <= 0 or book.best_bid <= 0 or book.best_ask < book.best_bid
        or book.bid_depth < 0 or book.ask_depth < 0
        or book.estimated_slippage_pct < 0 or config.max_spread_pct <= 0
        or config.max_slippage_pct <= 0 or config.min_depth_multiple <= 0
        or not 0 <= config.market_urgency_threshold <= 1
        or config.tick_size <= 0 or config.passive_offset_ticks < 0
        or not 0 <= urgency <= 1
    ):
        raise ValueError("invalid execution book or configuration")

    mid = (book.best_bid + book.best_ask) / 2
    spread_pct = (book.best_ask - book.best_bid) / mid * 100
    available_depth = book.ask_depth if direction == "BUY" else book.bid_depth
    if spread_pct > config.max_spread_pct + 1e-12:
        return ExecutionPlan(False, "NONE", direction, quantity, None, "spread_above_limit")
    if book.estimated_slippage_pct > config.max_slippage_pct + 1e-12:
        return ExecutionPlan(False, "NONE", direction, quantity, None, "slippage_above_limit")
    if available_depth < quantity * config.min_depth_multiple:
        return ExecutionPlan(False, "NONE", direction, quantity, None, "insufficient_depth")

    if urgency >= config.market_urgency_threshold:
        return ExecutionPlan(True, "MARKET", direction, quantity, None, "urgency_market")

    offset = config.passive_offset_ticks * config.tick_size
    if direction == "BUY":
        limit_price = min(book.best_ask - config.tick_size, book.best_bid + offset)
    else:
        limit_price = max(book.best_bid + config.tick_size, book.best_ask - offset)
    if limit_price <= 0:
        return ExecutionPlan(False, "NONE", direction, quantity, None, "invalid_passive_price")
    return ExecutionPlan(True, "LIMIT", direction, quantity, limit_price, "passive_limit")
