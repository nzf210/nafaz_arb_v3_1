import pytest

from directional_market_data import (
    CCXTDirectionalMarketDataProvider, DirectionalMarketDataConfig,
)
from directional_regime import RegimeThresholds


def _trend_rows(count=100, start=100.0, step=0.5, volume=100.0):
    rows = []
    price = start
    for index in range(count):
        price += step
        rows.append([index, price - 0.2, price + 1, price - 1, price, volume + index])
    return rows


def _swing_rows():
    prices = [
        (100, 90, 95), (105, 88, 98), (120, 95, 110),
        (110, 92, 100), (108, 85, 95), (103, 89, 97),
        (102, 90, 96), (104, 91, 98), (106, 92, 100),
    ]
    return [[i, close - 0.2, high, low, close, 200 + i * 10]
            for i, (high, low, close) in enumerate(prices)]


class FakeExchange:
    def __init__(self):
        def append_with_monotonic_timestamps(prefix, tail):
            return prefix + [
                [len(prefix) + index, *row[1:]]
                for index, row in enumerate(tail)
            ]

        swing = _swing_rows()
        self.data = {
            "4h": _trend_rows(100, 100, 0.5),
            "1h": append_with_monotonic_timestamps(swing, _trend_rows(50, 100, 0.2)),
            "15m": append_with_monotonic_timestamps(swing, _trend_rows(20, 100, 0.3)),
        }

    def fetch_ohlcv(self, symbol, timeframe, limit):
        return self.data[timeframe][-limit:]


def _config():
    return DirectionalMarketDataConfig(
        ema_fast_period=5, ema_slow_period=10, adx_period=3, atr_period=3,
        slope_lookback=2, volume_lookback=3, minimum_volume_ratio_15m=1,
        stop_buffer_atr=0.5, cost_per_unit_usdt=0.1, minimum_net_reward_risk=0.1,
        candle_limit_4h=100, candle_limit_1h=120, candle_limit_15m=120,
    )


def test_market_data_provider_uses_closed_multitimeframe_candles():
    provider = CCXTDirectionalMarketDataProvider(
        FakeExchange(), RegimeThresholds(10, 15, 25, 10), _config()
    )
    result = provider.evaluate("BTC/USDT")
    assert result.signal is None
    assert result.reason.startswith("entry_not_confirmed:")


def test_market_data_provider_fails_closed_on_exchange_fetch_error():
    class BrokenExchange:
        def fetch_ohlcv(self, symbol, timeframe, limit):
            raise RuntimeError("exchange timeout")

    provider = CCXTDirectionalMarketDataProvider(
        BrokenExchange(), RegimeThresholds(10, 15, 25, 10), _config()
    )
    result = provider.evaluate("BTC/USDT")
    assert result.signal is None
    assert result.reason.startswith("market_data_unavailable_or_invalid")



def test_market_data_provider_monitor_fetches_regime_structure_and_ticker():
    class MonitoringExchange(FakeExchange):
        def fetch_ticker(self, symbol):
            return {"last": 110.0}

    provider = CCXTDirectionalMarketDataProvider(
        MonitoringExchange(), RegimeThresholds(10, 15, 25, 10), _config()
    )
    snapshot = provider.monitor("BTC/USDT")
    assert snapshot.current_price == 110.0
    assert snapshot.atr_1h > 0
    assert snapshot.regime.value == "BULLISH_STRONG"



def test_market_data_provider_rejects_stale_candles_and_tickers():
    config = DirectionalMarketDataConfig(
        ema_fast_period=5, ema_slow_period=10, adx_period=3, atr_period=3,
        slope_lookback=2, volume_lookback=3, minimum_volume_ratio_15m=1,
        stop_buffer_atr=0.5, cost_per_unit_usdt=0.1, minimum_net_reward_risk=0.1,
        candle_limit_4h=100, candle_limit_1h=120, candle_limit_15m=120,
        max_candle_staleness_intervals=2,
    )
    provider = CCXTDirectionalMarketDataProvider(
        FakeExchange(), RegimeThresholds(10, 15, 25, 10), config,
        clock_ms=lambda: 100_000_000,
    )
    result = provider.evaluate("BTC/USDT")
    assert result.signal is None
    assert "stale" in result.reason

    class StaleTickerExchange(FakeExchange):
        def fetch_ticker(self, symbol):
            return {"last": 110.0, "timestamp": 0}

    ticker_config = DirectionalMarketDataConfig(
        ema_fast_period=5, ema_slow_period=10, adx_period=3, atr_period=3,
        slope_lookback=2, volume_lookback=3, minimum_volume_ratio_15m=1,
        stop_buffer_atr=0.5, cost_per_unit_usdt=0.1, minimum_net_reward_risk=0.1,
        candle_limit_4h=100, candle_limit_1h=120, candle_limit_15m=120,
        max_ticker_staleness_ms=30000,
    )
    ticker_provider = CCXTDirectionalMarketDataProvider(
        StaleTickerExchange(), RegimeThresholds(10, 15, 25, 10), ticker_config,
        clock_ms=lambda: 100_000,
    )
    with pytest.raises(ValueError, match="stale"):
        ticker_provider.monitor("BTC/USDT")
