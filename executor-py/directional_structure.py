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
    candles: Sequence[Candle], left_bars: int = 2, right_bars: int = 2
) -> StructureLevels:
    if left_bars < 1 or right_bars < 1:
        raise ValueError("left_bars and right_bars must be >= 1")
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
            last_high = current.high
        if all(current.low < item.low for item in (*left, *right)):
            last_low = current.low
    return StructureLevels(swing_high=last_high, swing_low=last_low)
