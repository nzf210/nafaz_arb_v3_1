"""Pure-Python indicators and closed-candle normalization for directional timeframes."""

import math
from typing import Iterable, List, Optional, Sequence, Tuple

from directional_regime import RegimeMetrics
from directional_structure import Candle


OHLCV = Tuple[float, float, float, float, float, float]


def normalize_closed_ohlcv(
    raw: Sequence[Sequence[float]], drop_forming: bool = True
) -> List[OHLCV]:
    """Normalize OHLCV rows and validate OHLC/timestamp/numeric integrity.

    ``drop_forming=True`` is for raw CCXT responses, whose last row may still be
    forming. ``drop_forming=False`` is for sources that already return only
    closed candles (e.g. the Go scanner's Redis snapshot), where dropping the
    last row would silently discard the newest closed candle and desynchronize
    the Python signal timestamp from the Go candidate.
    """
    minimum = 2 if drop_forming else 1
    if len(raw) < minimum:
        raise ValueError("at least %d OHLCV candles are required" % minimum)
    rows = raw[:-1] if drop_forming else raw
    result = []
    for candle in rows:
        if len(candle) < 6:
            raise ValueError("OHLCV candle must contain timestamp, OHLC, and volume")
        values = tuple(float(value) for value in candle[:6])
        if not all(math.isfinite(value) for value in values):
            raise ValueError("OHLCV values must be finite")
        _, open_price, high, low, close, volume = values
        if (
            min(open_price, high, low, close) <= 0 or volume < 0
            or high < max(open_price, close, low)
            or low > min(open_price, close, high)
        ):
            raise ValueError("invalid OHLCV candle")
        if result and values[0] <= result[-1][0]:
            raise ValueError("OHLCV timestamps must be strictly increasing")
        result.append(values)
    return result


def ema(values: Sequence[float], period: int) -> List[Optional[float]]:
    if period < 1:
        raise ValueError("EMA period must be >= 1")
    if len(values) < period:
        return [None] * len(values)
    if not all(math.isfinite(float(value)) for value in values):
        raise ValueError("EMA inputs must be finite")
    result: List[Optional[float]] = [None] * len(values)
    current = sum(values[:period]) / period
    result[period - 1] = current
    alpha = 2.0 / (period + 1.0)
    for index in range(period, len(values)):
        current = (float(values[index]) - current) * alpha + current
        result[index] = current
    return result


def atr_series(
    highs: Sequence[float], lows: Sequence[float], closes: Sequence[float], period: int
) -> List[Optional[float]]:
    if period < 1 or not (len(highs) == len(lows) == len(closes)):
        raise ValueError("ATR period or input lengths invalid")
    count = len(closes)
    result: List[Optional[float]] = [None] * count
    if count <= period:
        return result
    true_ranges = [0.0]
    for index in range(1, count):
        true_ranges.append(max(
            highs[index] - lows[index],
            abs(highs[index] - closes[index - 1]),
            abs(lows[index] - closes[index - 1]),
        ))
    current = sum(true_ranges[1:period + 1]) / period
    result[period] = current
    for index in range(period + 1, count):
        current = (current * (period - 1) + true_ranges[index]) / period
        result[index] = current
    return result


def adx_series(
    highs: Sequence[float], lows: Sequence[float], closes: Sequence[float], period: int
) -> List[Optional[float]]:
    if period < 2 or not (len(highs) == len(lows) == len(closes)):
        raise ValueError("ADX period or input lengths invalid")
    count = len(closes)
    result: List[Optional[float]] = [None] * count
    if count <= period * 2:
        return result

    tr = [0.0] * count
    plus_dm = [0.0] * count
    minus_dm = [0.0] * count
    for index in range(1, count):
        up = highs[index] - highs[index - 1]
        down = lows[index - 1] - lows[index]
        plus_dm[index] = up if up > down and up > 0 else 0.0
        minus_dm[index] = down if down > up and down > 0 else 0.0
        tr[index] = max(
            highs[index] - lows[index],
            abs(highs[index] - closes[index - 1]),
            abs(lows[index] - closes[index - 1]),
        )

    smooth_tr = sum(tr[1:period + 1])
    smooth_plus = sum(plus_dm[1:period + 1])
    smooth_minus = sum(minus_dm[1:period + 1])
    dx_values: List[Optional[float]] = [None] * count
    for index in range(period, count):
        if index > period:
            smooth_tr = smooth_tr - smooth_tr / period + tr[index]
            smooth_plus = smooth_plus - smooth_plus / period + plus_dm[index]
            smooth_minus = smooth_minus - smooth_minus / period + minus_dm[index]
        if smooth_tr <= 0:
            continue
        plus_di = 100.0 * smooth_plus / smooth_tr
        minus_di = 100.0 * smooth_minus / smooth_tr
        denominator = plus_di + minus_di
        dx_values[index] = 0.0 if denominator <= 0 else 100.0 * abs(plus_di - minus_di) / denominator

    first_adx_index = period * 2 - 1
    first_dx = [value for value in dx_values[period:first_adx_index + 1] if value is not None]
    if len(first_dx) < period:
        return result
    current = sum(first_dx) / period
    result[first_adx_index] = current
    for index in range(first_adx_index + 1, count):
        dx = dx_values[index]
        if dx is not None:
            current = (current * (period - 1) + dx) / period
            result[index] = current
    return result


def build_regime_metrics(
    closed_ohlcv: Sequence[OHLCV],
    ema_fast_period: int,
    ema_slow_period: int,
    adx_period: int,
    atr_period: int,
    slope_lookback: int,
) -> RegimeMetrics:
    if (
        ema_fast_period < 1 or ema_slow_period <= ema_fast_period
        or slope_lookback < 1 or ema_slow_period <= slope_lookback
        or adx_period < 2 or atr_period < 1
    ):
        raise ValueError("indicator periods or slope lookback are invalid")
    if len(closed_ohlcv) < max(ema_slow_period, adx_period * 2, atr_period + 1) + slope_lookback:
        raise ValueError("insufficient closed candles for regime indicators")
    highs = [c[2] for c in closed_ohlcv]
    lows = [c[3] for c in closed_ohlcv]
    closes = [c[4] for c in closed_ohlcv]
    fast = ema(closes, ema_fast_period)[-1]
    slow_series = ema(closes, ema_slow_period)
    slow = slow_series[-1]
    previous_slow = slow_series[-1 - slope_lookback]
    atr = atr_series(highs, lows, closes, atr_period)[-1]
    adx = adx_series(highs, lows, closes, adx_period)[-1]
    if any(value is None for value in (fast, slow, previous_slow, atr, adx)):
        raise ValueError("indicator warm-up is incomplete")
    if previous_slow <= 0 or closes[-1] <= 0:
        raise ValueError("invalid price basis for regime indicators")
    slope_pct = (slow - previous_slow) / previous_slow * 100.0
    atr_pct = atr / closes[-1] * 100.0
    return RegimeMetrics(
        close=closes[-1],
        ema_fast=fast,
        ema_slow=slow,
        adx=adx,
        atr_pct=atr_pct,
        ema_slow_slope_pct=slope_pct,
    )


def build_structure_candles(closed_ohlcv: Sequence[OHLCV]) -> List[Candle]:
    return [Candle(high=c[2], low=c[3], close=c[4]) for c in closed_ohlcv]


def volume_ratio(closed_ohlcv: Sequence[OHLCV], lookback: int) -> float:
    if lookback < 1 or len(closed_ohlcv) <= lookback:
        raise ValueError("insufficient candles for volume ratio")
    baseline = sum(c[5] for c in closed_ohlcv[-lookback - 1:-1]) / lookback
    if baseline <= 0:
        raise ValueError("volume baseline must be > 0")
    return closed_ohlcv[-1][5] / baseline


def confirmed_swing_levels(
    candles: Sequence[Candle], left_bars: int = 2, right_bars: int = 2
) -> tuple[List[float], List[float]]:
    if left_bars < 1 or right_bars < 1:
        raise ValueError("swing windows must be >= 1")
    highs: List[float] = []
    lows: List[float] = []
    for index in range(left_bars, len(candles) - right_bars):
        current = candles[index]
        neighbors = list(candles[index - left_bars:index]) + list(candles[index + 1:index + 1 + right_bars])
        if all(current.high > item.high for item in neighbors):
            highs.append(current.high)
        if all(current.low < item.low for item in neighbors):
            lows.append(current.low)
    return highs, lows


def validate_closed_candle_freshness(
    candles: Sequence[OHLCV],
    timeframe_ms: int,
    now_ms: int,
    max_stale_intervals: float = 2.0,
) -> None:
    if not candles or timeframe_ms <= 0 or max_stale_intervals <= 0:
        raise ValueError("candle freshness inputs are invalid")
    timestamp = candles[-1][0]
    if not math.isfinite(float(timestamp)) or timestamp < 0:
        raise ValueError("closed candle timestamp is invalid")
    age_ms = int(now_ms) - (int(timestamp) + int(timeframe_ms))
    if age_ms < -1000:
        raise ValueError("closed candle timestamp is in the future")
    if age_ms > int(timeframe_ms * max_stale_intervals):
        raise ValueError("closed OHLCV data is stale")
