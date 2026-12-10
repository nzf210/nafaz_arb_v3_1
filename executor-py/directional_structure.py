"""Confirmed 1H swing structure extraction."""

from dataclasses import dataclass
import math
from typing import Optional, Sequence


@dataclass(frozen=True)
class Candle:
    high: float
    low: float
    close: float


@dataclass(frozen=True)
class StructureLevels:
    swing_high: Optional[float]
    swing_low: Optional[float]


def find_confirmed_swings(
    candles: Sequence[Candle], left_bars: int = 2, right_bars: int = 2,
    reference_price: Optional[float] = None,
) -> StructureLevels:
    """Return confirmed 1H swing levels.

    With ``reference_price`` set, ``swing_low`` is the highest confirmed swing
    low below the price and ``swing_high`` the lowest confirmed swing high above
    it. That is the structure level actually protecting a fresh entry; taking
    the most recent swing instead can put the stop on the wrong side of price
    (e.g. a lone wick low above entry in an uptrend), which invalidates an
    otherwise valid signal.
    """
    if left_bars < 1 or right_bars < 1:
        raise ValueError("left_bars and right_bars must be >= 1")
    if reference_price is not None and (
        not math.isfinite(reference_price) or reference_price <= 0
    ):
        raise ValueError("reference price must be finite and > 0")
    for candle in candles:
        if not all(math.isfinite(v) for v in (candle.high, candle.low, candle.close)):
            raise ValueError("candle values must be finite")
        if candle.low <= 0 or candle.high < candle.low or candle.close <= 0:
            raise ValueError("invalid candle range or close")

    last_high = None
    last_low = None
    end = len(candles) - right_bars
    for index in range(left_bars, end):
        current = candles[index]
        left = candles[index - left_bars:index]
        right = candles[index + 1:index + 1 + right_bars]
        if all(current.high > item.high for item in (*left, *right)):
            if reference_price is None:
                last_high = current.high
            elif current.high > reference_price and (
                last_high is None or current.high < last_high
            ):
                last_high = current.high
        if all(current.low < item.low for item in (*left, *right)):
            if reference_price is None:
                last_low = current.low
            elif current.low < reference_price and (
                last_low is None or current.low > last_low
            ):
                last_low = current.low
    return StructureLevels(swing_high=last_high, swing_low=last_low)
