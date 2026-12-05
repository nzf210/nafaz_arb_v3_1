import pytest

from directional_market_data import DirectionalMarketDataConfig
from directional_raw_backtest import build_raw_candle_replay
from directional_regime import RegimeThresholds


def _rows(count, interval_ms, base=1_728_000_000_000, start=100.0, step=0.1):
    rows = []
    for index in range(count):
        close = start + index * step
        rows.append([
            base + index * interval_ms,
            close - 0.05, close + 0.5, close - 0.5, close, 100 + index,
        ])
    return rows


def _config():
    return DirectionalMarketDataConfig(
        ema_fast_period=5, ema_slow_period=10, adx_period=3, atr_period=3,
        slope_lookback=2, volume_lookback=3, minimum_volume_ratio_15m=1,
        stop_buffer_atr=0.5, cost_per_unit_usdt=0.1,
        minimum_net_reward_risk=0.1,
        candle_limit_4h=100, candle_limit_1h=120, candle_limit_15m=120,
    )


def test_raw_replay_builds_historical_bars_without_using_future_4h_candle():
    thresholds = RegimeThresholds(10, 15, 25, 10)
    candles_4h = _rows(15, 14_400_000)
    candles_1h = _rows(60, 3_600_000)
    candles_15m = _rows(220, 900_000)

    _, baseline_bars = build_raw_candle_replay(
        "BTC/USDT", "spot", candles_4h, candles_1h, candles_15m,
        _config(), thresholds,
    )
    future_4h = candles_4h + [[
        candles_4h[-1][0] + 14_400_000, 10_000, 10_001, 9_999, 10_000, 1,
    ]]
    _, extended_bars = build_raw_candle_replay(
        "BTC/USDT", "spot", future_4h, candles_1h, candles_15m,
        _config(), thresholds,
    )

    assert baseline_bars
    assert [bar.timestamp_ms for bar in baseline_bars] == [
        bar.timestamp_ms for bar in extended_bars
    ]
    assert [bar.regime for bar in baseline_bars] == [
        bar.regime for bar in extended_bars
    ]


def test_raw_replay_requires_explicit_funding_history_for_futures():
    with pytest.raises(ValueError, match="funding map is required"):
        build_raw_candle_replay(
            "BTC/USDT:USDT", "linear_perpetual",
            _rows(15, 14_400_000), _rows(60, 3_600_000),
            _rows(220, 900_000), _config(),
            RegimeThresholds(10, 15, 25, 10),
        )


def test_raw_replay_rejects_unaligned_candle_timestamps():
    candles_4h = _rows(15, 14_400_000)
    candles_4h[5][0] += 1
    with pytest.raises(ValueError, match="invalid 4h OHLCV"):
        build_raw_candle_replay(
            "BTC/USDT", "spot", candles_4h, _rows(60, 3_600_000),
            _rows(220, 900_000), _config(),
            RegimeThresholds(10, 15, 25, 10),
        )


def test_raw_replay_accepts_explicit_funding_series_for_futures():
    funding = {row[0]: 0.01 for row in _rows(220, 900_000)}
    signals, bars = build_raw_candle_replay(
        "BTC/USDT:USDT", "linear_perpetual",
        _rows(15, 14_400_000), _rows(60, 3_600_000),
        _rows(220, 900_000), _config(),
        RegimeThresholds(10, 15, 25, 10),
        funding_rate_pct_by_15m_timestamp=funding,
    )
    assert bars
    assert bars[-1].funding_rate_pct == 0.01
    assert isinstance(signals, list)



def test_raw_replay_delegates_signal_decisions_to_production_evaluator(monkeypatch):
    import directional_raw_backtest

    calls = []

    def evaluator(**kwargs):
        calls.append(kwargs)
        return type("Evaluation", (), {"signal": None, "reason": "test_capture"})()

    monkeypatch.setattr(directional_raw_backtest, "evaluate_directional_signal", evaluator)
    candles_15m = _rows(220, 900_000)
    # Confirm a swing high two completed bars before the final breakout candle.
    closes = [121.0, 122.0, 125.0, 123.0, 122.0, 123.0, 127.0]
    highs = [value + 0.2 for value in closes]
    highs[2] = 126.0
    for offset, (close, high) in enumerate(zip(closes, highs), start=len(candles_15m) - 7):
        row = candles_15m[offset]
        row[1] = close - 0.1
        row[2] = high
        row[3] = close - 0.5
        row[4] = close

    build_raw_candle_replay(
        "BTC/USDT", "spot", _rows(15, 14_400_000),
        _rows(60, 3_600_000), candles_15m, _config(),
        RegimeThresholds(10, 15, 25, 10),
    )

    assert calls
    assert calls[-1]["signal_timestamp_ms"] == candles_15m[-1][0]
    assert calls[-1]["regime_metrics_4h"] is not None
