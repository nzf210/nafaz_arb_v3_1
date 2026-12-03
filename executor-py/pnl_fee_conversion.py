"""Timestamp-aligned historical fee-token conversion helpers."""

import logging
import math
from typing import Any, Optional, Tuple

logger = logging.getLogger(__name__)


def convert_fee_to_usdt_historically(
    client: Any,
    cost: Any,
    currency: Any,
    timestamp_ms: Any,
) -> Optional[Tuple[float, str]]:
    """Estimate USDT value using the one-minute candle containing the fee timestamp.

    This is deliberately marked as an estimate: OHLCV candle close is not the
    exact conversion execution price. Missing/stale/misaligned history fails closed.
    """
    try:
        amount = float(cost)
        timestamp = int(float(timestamp_ms))
    except (TypeError, ValueError, OverflowError):
        return None
    token = str(currency or "").strip().upper()
    if not math.isfinite(amount) or amount < 0 or timestamp <= 0 or not token:
        return None
    if amount == 0:
        return 0.0, "actual"
    if token in ("USDT", "USD", "USDC"):
        return amount, "actual"

    fetch_ohlcv = getattr(client, "fetch_ohlcv", None)
    if not callable(fetch_ohlcv):
        return None
    minute_ms = timestamp - timestamp % 60_000
    for market_symbol, inverse in ((f"{token}/USDT", False), (f"USDT/{token}", True)):
        try:
            candles = fetch_ohlcv(market_symbol, timeframe="1m", since=minute_ms, limit=1)
        except Exception as exc:
            logger.debug("Historical fee conversion unavailable for %s: %s", market_symbol, exc)
            continue
        if not isinstance(candles, list) or not candles:
            continue
        candle = candles[0]
        if not isinstance(candle, (list, tuple)) or len(candle) < 5:
            continue
        try:
            candle_ts = int(candle[0])
            close = float(candle[4])
        except (TypeError, ValueError, OverflowError):
            continue
        if candle_ts != minute_ms or not math.isfinite(close) or close <= 0:
            continue
        converted = amount / close if inverse else amount * close
        if math.isfinite(converted) and converted >= 0:
            return converted, "historical_conversion"
    return None
