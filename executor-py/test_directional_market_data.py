import pytest

from directional_market_data import (
    CCXTDirectionalMarketDataProvider, DirectionalMarketDataConfig,
    RedisDirectionalMarketDataProvider, RedisDirectionalExecutionMarketData,
    _RedisSnapshotExchange,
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



def _daily_config(daily_ema_period=5, candle_limit_1d=30):
    return DirectionalMarketDataConfig(
        ema_fast_period=5, ema_slow_period=10, adx_period=3, atr_period=3,
        slope_lookback=2, volume_lookback=3, minimum_volume_ratio_15m=1,
        stop_buffer_atr=0.5, cost_per_unit_usdt=0.1, minimum_net_reward_risk=0.1,
        candle_limit_4h=100, candle_limit_1h=120, candle_limit_15m=120,
        candle_limit_1d=candle_limit_1d, daily_ema_period=daily_ema_period,
    )


def _daily_exchange(daily_rows):
    class DailyExchange(FakeExchange):
        def fetch_ohlcv(self, symbol, timeframe, limit):
            if timeframe == "1d":
                return daily_rows[-limit:]
            return super().fetch_ohlcv(symbol, timeframe, limit)
    return DailyExchange()


def test_daily_trend_veto_blocks_longing_a_crashed_daily_chart():
    # Daily price collapses to 1.0 from 100: close is far below its daily EMA,
    # while the 4H series still looks like a healthy bullish trend.
    crashed = [[i, 100 - i, 101 - i, 99 - i, max(1.0, 100 - i), 1000]
               for i in range(60)]
    provider = CCXTDirectionalMarketDataProvider(
        _daily_exchange(crashed), RegimeThresholds(10, 15, 25, 10),
        _daily_config(),
    )
    result = provider.evaluate("BTC/USDT")
    assert result.signal is None
    assert result.reason == "daily_trend_veto:long_against_downtrend"


def test_daily_trend_veto_fails_closed_when_daily_candles_missing():
    provider = CCXTDirectionalMarketDataProvider(
        FakeExchange(), RegimeThresholds(10, 15, 25, 10), _daily_config(),
    )
    result = provider.evaluate("BTC/USDT")
    assert result.signal is None
    assert result.reason.startswith("daily_trend_unavailable")


def test_daily_trend_veto_is_disabled_by_default():
    config = _daily_config(daily_ema_period=0, candle_limit_1d=0)
    provider = CCXTDirectionalMarketDataProvider(
        FakeExchange(), RegimeThresholds(10, 15, 25, 10), config,
    )
    result = provider.evaluate("BTC/USDT")
    # No daily fetch happens: the verdict is the normal 15m gate.
    assert result.reason.startswith("entry_not_confirmed:")


def test_daily_config_needs_limit_above_ema_period():
    with pytest.raises(ValueError, match="daily"):
        DirectionalMarketDataConfig(
            ema_fast_period=5, ema_slow_period=10, adx_period=3, atr_period=3,
            slope_lookback=2, volume_lookback=3, minimum_volume_ratio_15m=1,
            stop_buffer_atr=0.5, cost_per_unit_usdt=0.1, minimum_net_reward_risk=0.1,
            candle_limit_4h=100, candle_limit_1h=120, candle_limit_15m=120,
            candle_limit_1d=10, daily_ema_period=20,
        )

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


def test_redis_snapshot_exchange_reads_only_closed_sorted_candles():
    import json

    class FakeRedis:
        def get(self, key):
            assert key == "directional:opportunity:okx:BTC/USDT"
            return json.dumps({
                "schema_version": "directional.v1",
                "exchange": "okx",
                "symbol": "BTC/USDT",
                "market_type": "spot",
                "opportunity_id": "fixture-opportunity",
                "market_data": {"snapshot_timestamp_ms": 2500, "candles": {"4h": [
                    {"timestamp_ms": 2000, "open": 2, "high": 3, "low": 1, "close": 2.5, "volume": 10, "closed": True},
                    {"timestamp_ms": 1000, "open": 1, "high": 2, "low": 0.5, "close": 1.5, "volume": 8, "closed": True},
                    {"timestamp_ms": 3000, "open": 3, "high": 4, "low": 2, "close": 3.5, "volume": 0, "closed": False},
                ]}}
            })

    class TickerExchange:
        def fetch_ticker(self, symbol):
            return {"last": 2.5}

    adapter = _RedisSnapshotExchange(TickerExchange(), FakeRedis(), "okx", clock_ms=lambda: 3000)
    rows = adapter.fetch_ohlcv("BTC/USDT", "4h", 10)
    assert [row[0] for row in rows] == [1000, 2000]
    assert rows[-1][4] == 2.5


def test_redis_snapshot_exchange_rejects_stale_market_snapshot():
    import json

    class FakeRedis:
        def get(self, key):
            return json.dumps({
                "schema_version": "directional.v1",
                "exchange": "okx",
                "symbol": "BTC/USDT",
                "market_type": "spot",
                "market_data": {"snapshot_timestamp_ms": 1000, "candles": {}},
            })

    adapter = _RedisSnapshotExchange(
        object(), FakeRedis(), "okx", clock_ms=lambda: 500_001,
    )
    with pytest.raises(ValueError, match="stale"):
        adapter._snapshot("BTC/USDT")


def test_redis_directional_provider_requires_go_candidate_before_python_evaluation():
    class FakeRedis:
        def get(self, key):
            assert key == "directional:candidate:latest:okx:BTC/USDT"
            return None

    provider = RedisDirectionalMarketDataProvider(
        FakeExchange(), FakeRedis(), "okx", "spot",
        RegimeThresholds(10, 15, 25, 10), _config(),
    )
    result = provider.evaluate("BTC/USDT")
    assert result.signal is None
    assert result.reason == "go_directional_candidate_missing"



def test_redis_directional_provider_rejects_legacy_or_untrusted_candidate_schema():
    import json

    class FakeRedis:
        def get(self, key):
            assert key == "directional:candidate:latest:okx:BTC/USDT"
            return json.dumps({
                "schema_version": "directional.v1",
                "exchange": "okx",
                "symbol": "BTC/USDT",
                "market_type": "spot",
                "action": "SPOT_LONG",
                # Missing screening stage and explicit Python validation requirement.
            })

    provider = RedisDirectionalMarketDataProvider(
        FakeExchange(), FakeRedis(), "okx", "spot",
        RegimeThresholds(10, 15, 25, 10), _config(),
    )
    result = provider.evaluate("BTC/USDT")
    assert result.signal is None
    assert result.reason == "go_directional_candidate_schema_or_stage_invalid"



def test_redis_directional_provider_rejects_go_python_screening_ema_mismatch():
    import json

    class FakeRedis:
        def get(self, key):
            return json.dumps({
                "schema_version": "directional.v1",
                "stage": "market_screen",
                "requires_python_validation": True,
                "screening_ema_fast_period": 9,
                "screening_ema_slow_period": 10,
                "exchange": "okx",
                "symbol": "BTC/USDT",
                "market_type": "spot",
            })

    provider = RedisDirectionalMarketDataProvider(
        FakeExchange(), FakeRedis(), "okx", "spot",
        RegimeThresholds(10, 15, 25, 10), _config(),
    )
    result = provider.evaluate("BTC/USDT")
    assert result.signal is None
    assert result.reason == "go_directional_candidate_screening_config_mismatch"


def test_redis_directional_execution_market_data_reads_fresh_shared_scanner_book():
    import json

    class FakeRedis:
        def get(self, key):
            assert key == "directional:market:book:okx:BTC/USDT"
            return json.dumps({
                "schema_version": "directional.market_book.v1",
                "exchange": "okx",
                "symbol": "BTC/USDT",
                "market_type": "spot",
                "timestamp_ms": 100_000,
                "eligible_venue_count": 2,
                "eligible_exchanges": ["mexc", "okx"],
                "bids": [{"price": 100.0, "quantity": 2.0}],
                "asks": [{"price": 100.2, "quantity": 3.0}],
            })

    adapter = RedisDirectionalExecutionMarketData(
        object(), FakeRedis(), "okx", "spot", clock_ms=lambda: 105_000,
    )
    book = adapter.fetch_order_book("BTC/USDT", 10)
    assert book["timestamp"] == 100_000
    assert book["bids"] == [[100.0, 2.0]]
    assert book["asks"] == [[100.2, 3.0]]


def test_redis_directional_execution_market_data_accepts_hedge_selected_single_venue_book():
    import json

    payload = {
        "schema_version": "directional.market_book.v1",
        "exchange": "okx", "symbol": "BTC/USDT", "market_type": "spot",
        "timestamp_ms": 100_000, "eligible_venue_count": 1,
        "eligible_exchanges": ["okx"],
        "bids": [{"price": 100.0, "quantity": 2.0}],
        "asks": [{"price": 100.2, "quantity": 3.0}],
    }

    class FakeRedis:
        def get(self, key):
            return json.dumps(payload)

    adapter = RedisDirectionalExecutionMarketData(
        object(), FakeRedis(), "okx", "spot", clock_ms=lambda: 100_001,
    )
    book = adapter.fetch_order_book("BTC/USDT")
    assert book["timestamp"] == 100_000
    assert book["bids"] == [[100.0, 2.0]]
    stale_adapter = RedisDirectionalExecutionMarketData(
        object(), FakeRedis(), "okx", "spot", clock_ms=lambda: 120_001,
    )
    with pytest.raises(ValueError, match="stale"):
        stale_adapter.fetch_order_book("BTC/USDT")


def test_redis_directional_provider_does_not_recheck_hedge_venue_selection():
    import json

    now_ms = 1_000_000
    candidate = {
        "schema_version": "directional.v1",
        "stage": "market_screen",
        "requires_python_validation": True,
        "screening_ema_fast_period": 5,
        "screening_ema_slow_period": 10,
        "exchange": "okx",
        "symbol": "BTC/USDT",
        "market_type": "spot",
        "opportunity_id": "fixture",
        "generated_at_ms": now_ms - 100,
        "expires_at_ms": now_ms + 60_000,
        "signal_timestamp_ms": now_ms - 1_000,
    }
    snapshot = {
        "schema_version": "directional.v1",
        "exchange": "okx",
        "symbol": "BTC/USDT",
        "market_type": "spot",
        "opportunity_id": "fixture",
        "eligible_venue_count": 1,
        "eligible_exchanges": ["okx"],
        "market_data": {"snapshot_timestamp_ms": now_ms - 100, "candles": {"15m": []}},
    }

    class FakeRedis:
        def get(self, key):
            if key == "directional:candidate:latest:okx:BTC/USDT":
                return json.dumps(candidate)
            if key == "directional:opportunity:okx:BTC/USDT":
                return json.dumps(snapshot)
            raise AssertionError(key)

    provider = RedisDirectionalMarketDataProvider(
        FakeExchange(), FakeRedis(), "okx", "spot",
        RegimeThresholds(10, 15, 25, 10), _config(),
        clock_ms=lambda: now_ms,
    )
    result = provider.evaluate("BTC/USDT")
    assert result.signal is None
    assert result.reason == "go_directional_candidate_snapshot_missing_15m"

def _closed_snapshot_candles(count, start_ts, interval_ms, start_price, step, volume=100.0):
    rows = []
    price = start_price
    for index in range(count):
        price += step
        rows.append({
            "timestamp_ms": start_ts + index * interval_ms,
            "open": price - 0.2, "high": price + 1.0,
            "low": price - 1.0, "close": price,
            "volume": volume + index, "closed": True,
        })
    return rows

def _positive_snapshot_fixture(now_ms):
    """Build a Redis snapshot whose newest closed 15m candle is the Go signal candle."""
    interval_15m = 900_000
    interval_1h = 3_600_000
    interval_4h = 14_400_000
    # 4H: strong uptrend so regime is BULLISH_STRONG.
    candles_4h = _closed_snapshot_candles(60, now_ms - 60 * interval_4h, interval_4h, 100.0, 1.0)
    # 1H: swing structure with a confirmed swing low below entry.
    swing = [
        (105, 95, 100), (110, 98, 105), (130, 105, 125), (120, 110, 115),
        (115, 100, 110), (112, 95, 105), (110, 98, 108), (112, 100, 110),
        (115, 102, 112), (120, 105, 118), (125, 108, 122), (130, 110, 128),
    ]
    candles_1h = []
    for index, (high, low, close) in enumerate(swing):
        candles_1h.append({
            "timestamp_ms": now_ms - (len(swing) - index) * interval_1h,
            "open": close - 0.2, "high": high, "low": low,
            "close": close, "volume": 200.0, "closed": True,
        })
    # 15M: a confirmed swing high followed by a breakout above it.
    highs_lows_closes = [
        (101, 99, 100), (102, 100, 101), (104, 101, 103), (106, 103, 105),
        (108, 105, 107), (110, 107, 109), (112, 109, 111), (110, 108, 109),
        (108, 106, 107), (107, 105, 106), (108, 106, 107), (109, 107, 108),
        (110, 108, 109), (111, 109, 110), (112, 110, 111), (113, 111, 112),
        (114, 112, 113), (115, 113, 114), (116, 114, 115), (117, 115, 116),
    ]
    candles_15m = []
    for index, (high, low, close) in enumerate(highs_lows_closes):
        candles_15m.append({
            "timestamp_ms": now_ms - (len(highs_lows_closes) - index) * interval_15m,
            "open": close - 0.2, "high": high, "low": low,
            "close": close, "volume": 300.0 + index, "closed": True,
        })
    signal_ts = candles_15m[-1]["timestamp_ms"]
    return {
        "schema_version": "directional.v1",
        "exchange": "okx",
        "symbol": "BTC/USDT",
        "market_type": "spot",
        "opportunity_id": "fixture-positive",
        "market_data": {
            "snapshot_timestamp_ms": now_ms - 100,
            "candles": {"4h": candles_4h, "1h": candles_1h, "15m": candles_15m},
        },
    }, signal_ts

def test_go_candidate_to_redis_snapshot_to_python_signal_end_to_end():
    """Positive path: a valid Go candidate must yield a Python signal whose
    timestamp equals the Go candidate's signal_timestamp_ms."""
    import json

    now_ms = 1_800_000_000_000
    snapshot, signal_ts = _positive_snapshot_fixture(now_ms)
    candidate = {
        "schema_version": "directional.v1",
        "stage": "market_screen",
        "requires_python_validation": True,
        "screening_ema_fast_period": 5,
        "screening_ema_slow_period": 10,
        "exchange": "okx",
        "symbol": "BTC/USDT",
        "market_type": "spot",
        "opportunity_id": "fixture-positive",
        "action": "SPOT_LONG",
        "generated_at_ms": now_ms - 100,
        "expires_at_ms": now_ms + 60_000,
        "signal_timestamp_ms": signal_ts,
    }

    class FakeRedis:
        def get(self, key):
            if key == "directional:candidate:latest:okx:BTC/USDT":
                return json.dumps(candidate)
            if key == "directional:opportunity:okx:BTC/USDT":
                return json.dumps(snapshot)
            raise AssertionError(key)

    config = DirectionalMarketDataConfig(
        ema_fast_period=5, ema_slow_period=10, adx_period=3, atr_period=3,
        slope_lookback=2, volume_lookback=3, minimum_volume_ratio_15m=1,
        stop_buffer_atr=0.5, cost_per_unit_usdt=0.1, minimum_net_reward_risk=0.1,
        candle_limit_4h=100, candle_limit_1h=120, candle_limit_15m=120,
        swing_left_bars=2, swing_right_bars=2,
        max_candle_staleness_intervals=None,
    )
    provider = RedisDirectionalMarketDataProvider(
        FakeExchange(), FakeRedis(), "okx", "spot",
        RegimeThresholds(10, 15, 25, 10), config,
        clock_ms=lambda: now_ms,
    )
    result = provider.evaluate("BTC/USDT")
    assert result.signal is not None, result.reason
    assert result.reason == "signal_validated"
    assert result.signal.signal_timestamp_ms == signal_ts
    assert result.signal.action.value == "SPOT_LONG"

def test_redis_snapshot_keeps_newest_closed_candle_for_signal_timestamp():
    """The closed-only snapshot must not lose its newest closed candle."""
    import json

    now_ms = 1_800_000_000_000
    snapshot, signal_ts = _positive_snapshot_fixture(now_ms)

    class FakeRedis:
        def get(self, key):
            return json.dumps(snapshot)

    adapter = _RedisSnapshotExchange(
        FakeExchange(), FakeRedis(), "okx", clock_ms=lambda: now_ms,
    )
    rows = adapter.fetch_ohlcv("BTC/USDT", "15m", 120)
    assert rows[-1][0] == signal_ts
