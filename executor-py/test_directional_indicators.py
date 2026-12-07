import pytest

from directional_indicators import (
    adx_series, atr_series, build_regime_metrics, ema,
    normalize_closed_ohlcv, volume_ratio,
)


def _ohlcv(count=80):
    rows = []
    price = 100.0
    for index in range(count):
        price += 0.5
        rows.append([index, price - 0.2, price + 1, price - 1, price, 100 + index])
    return rows


def test_closed_ohlcv_drops_forming_candle_and_validates_values():
    raw = _ohlcv(10)
    closed = normalize_closed_ohlcv(raw)
    assert len(closed) == 9
    assert closed[-1][0] == 8
    with pytest.raises(ValueError):
        normalize_closed_ohlcv([[1, 1, 1, 1, 1]])


def test_closed_ohlcv_can_preserve_last_candle_when_source_marks_all_closed():
    raw = _ohlcv(10)
    closed = normalize_closed_ohlcv(raw, drop_last=False)
    assert len(closed) == 10
    assert closed[-1][0] == 9


def test_ema_atr_and_adx_series_have_expected_warmup_and_finite_values():
    closed = normalize_closed_ohlcv(_ohlcv(80))
    highs = [c[2] for c in closed]
    lows = [c[3] for c in closed]
    closes = [c[4] for c in closed]
    ema_values = ema(closes, 10)
    atr_values = atr_series(highs, lows, closes, 14)
    adx_values = adx_series(highs, lows, closes, 14)
    assert ema_values[8] is None and ema_values[9] is not None
    assert atr_values[13] is None and atr_values[14] is not None
    assert adx_values[-1] is not None
    assert 0 <= adx_values[-1] <= 100


def test_regime_metrics_and_volume_ratio_build_from_closed_candles():
    closed = normalize_closed_ohlcv(_ohlcv(100))
    metrics = build_regime_metrics(
        closed, ema_fast_period=10, ema_slow_period=30,
        adx_period=14, atr_period=14, slope_lookback=5,
    )
    assert metrics.close > metrics.ema_fast > metrics.ema_slow
    assert metrics.ema_slow_slope_pct > 0
    assert metrics.atr_pct > 0
    assert metrics.adx > 0
    assert volume_ratio(closed, 10) > 1


def test_indicators_reject_insufficient_or_invalid_data():
    closed = normalize_closed_ohlcv(_ohlcv(20))
    with pytest.raises(ValueError):
        build_regime_metrics(closed, 5, 10, 14, 14, 2)
    with pytest.raises(ValueError):
        ema([1, float("nan"), 2], 2)
    with pytest.raises(ValueError):
        volume_ratio(closed, 50)



def test_closed_candle_freshness_rejects_stale_and_future_data():
    from directional_indicators import validate_closed_candle_freshness
    candles = [(2000, 1, 2, 0.5, 1.5, 10)]
    validate_closed_candle_freshness(candles, 1000, 4000, 2)
    with pytest.raises(ValueError, match="stale"):
        validate_closed_candle_freshness(candles, 1000, 6001, 2)
    with pytest.raises(ValueError, match="future"):
        validate_closed_candle_freshness(candles, 1000, 1999, 2)
