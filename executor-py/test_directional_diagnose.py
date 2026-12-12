"""Tests for the read-only Directional signal diagnostics."""

import json

from directional_diagnose import (
    DiagnosticSettings,
    collect_report,
    diagnose_candles,
    estimated_cost_per_unit,
)
from directional_regime import RegimeThresholds

HOUR_MS = 3_600_000
FOUR_HOURS_MS = 4 * HOUR_MS
MINUTE_15_MS = 900_000


def _settings(**overrides):
    values = dict(
        regime=RegimeThresholds(
            adx_sideways_max=15, adx_weak_min=20,
            adx_strong_min=30, atr_pct_extreme_min=8,
        ),
        ema_fast_period=20,
        ema_slow_period=50,
        adx_period=14,
        atr_period=14,
        slope_lookback=5,
        volume_lookback=20,
        minimum_volume_ratio_15m=1.2,
        stop_buffer_atr=0.5,
        minimum_net_reward_risk=1.2,
        swing_left_bars=2,
        swing_right_bars=2,
        candle_limit_4h=120,
        candle_limit_1h=120,
        candle_limit_15m=120,
        max_candle_staleness_intervals=2.0,
        max_ticker_staleness_ms=30_000,
        execution_max_slippage_pct=0.1,
        funding_buffer_pct=0.05,
    )
    values.update(overrides)
    return DiagnosticSettings(**values)


def _candles(prices, last_ts_ms, interval_ms, volumes=None):
    rows = []
    count = len(prices)
    for index, price in enumerate(prices):
        volume = 100.0 if volumes is None else volumes[index]
        rows.append([
            last_ts_ms - (count - 1 - index) * interval_ms,
            price, price + 0.2, price - 0.2, price, volume,
        ])
    return rows


def _trend(count, start, step):
    return [start + index * step for index in range(count)]


def _trending_4h():
    return _trend(120, 50.0, 0.5)


def _structure_1h():
    prices = [101.0] * 120
    prices[30] = 99.5   # confirmed swing low below the entry
    prices[50] = 106.0  # confirmed swing high above the entry
    return prices


def _breakout_15m():
    prices = [100.0] * 60
    prices[30] = 100.3  # swing high that the last candle breaks
    prices[-1] = 101.0
    volumes = [100.0] * 60
    volumes[-1] = 300.0
    return prices, volumes


def test_diagnose_candles_confirms_a_valid_setup():
    prices_15m, volumes_15m = _breakout_15m()
    now = 1_800_000_000_000
    result = diagnose_candles(
        _settings(),
        "okx",
        "BTC/USDT",
        "spot",
        _candles(_trending_4h(), now - FOUR_HOURS_MS, FOUR_HOURS_MS),
        _candles(_structure_1h(), now - HOUR_MS, HOUR_MS),
        _candles(prices_15m, now - MINUTE_15_MS, MINUTE_15_MS, volumes_15m),
        signal_timestamp_ms=now - MINUTE_15_MS,
    )

    assert result["regime"] == "BULLISH_STRONG"
    assert result["action"] == "SPOT_LONG"
    assert result["engine_verdict"] == "signal_validated"
    assert result["volume_ratio"] >= 1.2
    assert result["break_pct"] > 0
    assert result["tp1"] == 106.2
    assert result["tp1_net_rr"] >= 1.2


def test_diagnose_candles_rejects_new_high_without_overhead_target():
    # A clean uptrend has no confirmed 1H swing high above the entry, so the
    # structure-target gate can never pass even though the 4H regime is strong.
    prices_1h = _trend(120, 90.0, 0.17)
    prices_1h[20] = 92.0  # only swing low, deliberately no overhead swing high
    prices_15m, volumes_15m = _breakout_15m()
    prices_15m = [price + 9.5 for price in prices_15m]
    prices_15m[-1] = prices_1h[-1]
    now = 1_800_000_000_000

    result = diagnose_candles(
        _settings(),
        "okx",
        "BTC/USDT",
        "spot",
        _candles(_trending_4h(), now - FOUR_HOURS_MS, FOUR_HOURS_MS),
        _candles(prices_1h, now - HOUR_MS, HOUR_MS),
        _candles(prices_15m, now - MINUTE_15_MS, MINUTE_15_MS, volumes_15m),
        signal_timestamp_ms=now - MINUTE_15_MS,
    )

    assert result["regime"] == "BULLISH_STRONG"
    assert result["engine_verdict"] == "no_structure_target_meets_net_reward_risk"


def test_estimated_cost_matches_round_trip_formula():
    settings = _settings()
    cost = estimated_cost_per_unit(settings, "spot", 100.0, 0.001)
    expected = 100.0 * (2 * 0.001 + 2 * 0.1 / 100)
    assert abs(cost - expected) < 1e-9
    perp = estimated_cost_per_unit(settings, "linear_perpetual", 100.0, 0.001)
    assert abs(perp - (expected + 100.0 * 0.05 / 100)) < 1e-9


class _FakeRedis:
    """Read-only Redis double: intentionally exposes no write methods."""

    def __init__(self, values):
        self.values = dict(values)

    def get(self, key):
        return self.values.get(key)

    def scan_iter(self, pattern, count=None):
        prefix = pattern[:-1] if pattern.endswith("*") else pattern
        return iter([key for key in self.values if key.startswith(prefix)])

    def hgetall(self, key):
        return self.values.get(key, {})

    def hget(self, key, field):
        return self.values.get(key, {}).get(field)


def _snapshot_payload(now):
    prices_15m, volumes_15m = _breakout_15m()
    last_15m = now - MINUTE_15_MS
    candles = {
        "4h": [
            {"timestamp_ms": row[0], "open": row[1], "high": row[2],
             "low": row[3], "close": row[4], "volume": row[5], "closed": True}
            for row in _candles(_trending_4h(), now - FOUR_HOURS_MS, FOUR_HOURS_MS)
        ],
        "1h": [
            {"timestamp_ms": row[0], "open": row[1], "high": row[2],
             "low": row[3], "close": row[4], "volume": row[5], "closed": True}
            for row in _candles(_structure_1h(), now - HOUR_MS, HOUR_MS)
        ],
        "15m": [
            {"timestamp_ms": row[0], "open": row[1], "high": row[2],
             "low": row[3], "close": row[4], "volume": row[5], "closed": True}
            for row in _candles(prices_15m, last_15m, MINUTE_15_MS, volumes_15m)
        ],
    }
    snapshot = {
        "schema_version": "directional.v1",
        "opportunity_id": "opp-1",
        "exchange": "okx",
        "symbol": "BTC/USDT",
        "market_type": "spot",
        "market_data": {
            "snapshot_timestamp_ms": now - 1_000,
            "candles": candles,
        },
    }
    candidate = {
        "schema_version": "directional.v1",
        "stage": "market_screen",
        "requires_python_validation": True,
        "screening_ema_fast_period": 20,
        "screening_ema_slow_period": 50,
        "candidate_id": "cand-1",
        "opportunity_id": "opp-1",
        "exchange": "okx",
        "symbol": "BTC/USDT",
        "market_type": "spot",
        "action": "SPOT_LONG",
        "regime": "bullish_bias",
        "reference_price": 101.0,
        "signal_timestamp_ms": last_15m,
        "generated_at_ms": now - 1_000,
        "expires_at_ms": now + 20 * 60 * 1000,
    }
    return snapshot, candidate


def test_collect_report_reads_only_and_summarizes_gates():
    now = 1_800_000_000_000
    snapshot, candidate = _snapshot_payload(now)
    fake = _FakeRedis({
        "directional:candidate:latest:okx:BTC/USDT": json.dumps(candidate),
        "directional:opportunity:okx:BTC/USDT": json.dumps(snapshot),
        "core:kill_switch": "false",
        "directional:scanner:health": json.dumps({
            "status": "healthy", "updated_at_ms": now - 5_000, "last_error": "",
        }),
        "directional:scanner:metrics": {
            "opportunities_seen": "120", "candidates_written": "3",
        },
        "directional:executor:metrics": {
            "scans": "20", "spot_no_signal:regime_blocks_entry:SIDEWAYS": "7",
        },
        "directional:opportunities:active": json.dumps({
            "schema_version": "directional.universe.v1",
            "version": 4,
            "generated_at_ms": now - 30_000,
            "status": "ready",
            "market_count": 1,
            "assets": {"BTC": [{"schema_version": "directional.v1"}]},
        }),
    })
    report = collect_report(fake, _config(), now_ms=now)

    assert not hasattr(fake, "set")
    assert report["kill_switch"] == "false"
    assert report["universe"]["status"] == "ready"
    assert report["universe"]["age_ms"] == 30_000
    assert report["candidates"]["total"] == 1
    row = report["rows"][0]
    assert row["signal"] is True
    assert row["verdict"] == "signal_validated"
    assert row["regime"] == "BULLISH_STRONG"
    assert report["scanner_metrics"][0] == {"field": "opportunities_seen", "count": 120}
    assert report["executor_metrics"][0]["field"] == "scans"
    assert report["verdict_counts"] == {"signal_validated": 1}


def _config():
    return {
        "enabled": True,
        "indicators": {
            "ema_fast_period": 20, "ema_slow_period": 50,
            "adx_period": 14, "atr_period": 14,
            "slope_lookback": 5, "volume_lookback": 20,
            "swing_left_bars": 2, "swing_right_bars": 2,
            "candle_limit_4h": 120, "candle_limit_1h": 120,
            "candle_limit_15m": 120,
            "max_candle_staleness_intervals": 2.0,
            "max_ticker_staleness_ms": 30_000,
        },
        "regime": {
            "adx_sideways_max": 15, "adx_weak_min": 20,
            "adx_strong_min": 30, "atr_pct_extreme_min": 8,
        },
        "entry": {"minimum_volume_ratio_15m": 1.2},
        "stop": {"buffer_atr": 0.5},
        "take_profit": {"minimum_net_reward_risk": 1.2},
        "execution_5m": {"max_slippage_pct": 0.1, "funding_buffer_pct": 0.05},
    }
