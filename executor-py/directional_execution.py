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
    # "passive" keeps the original behaviour (take liquidity only when the 5M
    # urgency score clears market_urgency_threshold, otherwise rest a postOnly
    # limit at the touch). "market" always takes liquidity once the spread,
    # slippage, and depth guards pass. Production produced zero fills with the
    # passive default: a breakout entry rested at the near touch and was
    # cancelled 20s later without trading.
    entry_liquidity_mode: str = "passive"


@dataclass(frozen=True)
class ExecutionPlan:
    accepted: bool
    order_type: str
    side: str
    quantity: float
    limit_price: Optional[float]
    reason: str


def execution_book_for_side(orderbook, side: str, quantity: float) -> ExecutionBook:
    direction = side.strip().upper()
    if direction not in ("BUY", "SELL"):
        raise ValueError("execution side must be BUY or SELL")
    if not math.isfinite(quantity) or quantity <= 0:
        raise ValueError("execution quantity must be finite and > 0")
    bids = orderbook.get("bids") if isinstance(orderbook, dict) else None
    asks = orderbook.get("asks") if isinstance(orderbook, dict) else None
    if not bids or not asks:
        raise ValueError("order book requires non-empty bids and asks")
    normalized_bids = [(float(level[0]), float(level[1])) for level in bids if len(level) >= 2]
    normalized_asks = [(float(level[0]), float(level[1])) for level in asks if len(level) >= 2]
    if not normalized_bids or not normalized_asks:
        raise ValueError("order book levels are invalid")
    if not all(math.isfinite(v) and v > 0 for level in normalized_bids + normalized_asks for v in level):
        raise ValueError("order book levels must be finite and positive")
    normalized_bids.sort(key=lambda level: level[0], reverse=True)
    normalized_asks.sort(key=lambda level: level[0])
    best_bid = normalized_bids[0][0]
    best_ask = normalized_asks[0][0]
    if best_bid >= best_ask:
        raise ValueError("order book is crossed or locked")
    bid_depth = sum(amount for _, amount in normalized_bids)
    ask_depth = sum(amount for _, amount in normalized_asks)
    levels = normalized_asks if direction == "BUY" else normalized_bids
    remaining = quantity
    quote_total = 0.0
    filled = 0.0
    for price, amount in levels:
        take = min(remaining, amount)
        quote_total += take * price
        filled += take
        remaining -= take
        if remaining <= 1e-12:
            break
    if remaining > 1e-12:
        raise ValueError("order book depth is insufficient to estimate requested quantity")
    vwap = quote_total / filled
    mid = (best_bid + best_ask) / 2
    slippage_pct = (
        (vwap - mid) / mid * 100 if direction == "BUY"
        else (mid - vwap) / mid * 100
    )
    return ExecutionBook(
        best_bid=best_bid,
        best_ask=best_ask,
        bid_depth=bid_depth,
        ask_depth=ask_depth,
        estimated_slippage_pct=max(0.0, slippage_pct),
    )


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
        or config.entry_liquidity_mode not in ("passive", "market")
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

    if config.entry_liquidity_mode == "market":
        return ExecutionPlan(True, "MARKET", direction, quantity, None, "liquidity_mode_market")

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
