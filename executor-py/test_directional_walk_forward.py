from types import SimpleNamespace

import pytest

import directional_walk_forward as walk_forward
from directional_backtest import BacktestConfig
from directional_market_data import DirectionalMarketDataConfig
from directional_regime import RegimeThresholds


def _market_config():
    return DirectionalMarketDataConfig(
        ema_fast_period=5, ema_slow_period=10, adx_period=3, atr_period=3,
        slope_lookback=2, volume_lookback=3, minimum_volume_ratio_15m=1,
        stop_buffer_atr=0.5, cost_per_unit_usdt=0.1,
        minimum_net_reward_risk=0.1,
    )


def _backtest_config():
    return BacktestConfig(
        initial_equity_usdt=1000, risk_pct=0.01, max_trade_risk_usdt=10,
        max_daily_loss_usdt=10, fee_pct_per_side=0.1,
        slippage_pct_per_side=0.05, quantity_step=0.001,
        minimum_quantity=0.001, minimum_notional_usdt=5,
        trailing_buffer_atr=0.5, funding_buffer_pct=0,
    )


def _fold(fold_id="fold-1", test_start=1_800_000, test_end=4_500_000):
    return walk_forward.WalkForwardFold(
        fold_id=fold_id,
        train_start_ms=100_000, train_end_ms=900_000,
        validation_start_ms=900_000, validation_end_ms=1_700_000,
        test_start_ms=test_start, test_end_ms=test_end,
        market_config=_market_config(),
        regime_thresholds=RegimeThresholds(10, 15, 25, 10),
        backtest_config=_backtest_config(),
    )


def test_walk_forward_rejects_overlapping_or_out_of_order_windows():
    with pytest.raises(ValueError, match="chronological and non-overlapping"):
        _fold(test_start=1_600_000)

    first = _fold("first", 1_800_000, 4_500_000)
    second = _fold("second", 4_000_000, 6_000_000)
    with pytest.raises(ValueError, match="must not overlap"):
        walk_forward.run_walk_forward(
            symbol="BTC/USDT", market_type="spot",
            candles_4h=[[1, 1, 1, 1, 1, 1]],
            candles_1h=[[1, 1, 1, 1, 1, 1]],
            candles_15m=[[1, 1, 1, 1, 1, 1]],
            folds=[first, second],
        )


def test_walk_forward_truncates_future_data_and_filters_signals_to_test_window(monkeypatch):
    captured = {}

    class FakeBacktester:
        def __init__(self, config):
            self.config = config

        def run(self, signals, bars_by_symbol):
            captured["signals"] = list(signals)
            captured["bars"] = list(bars_by_symbol["BTC/USDT"])
            return SimpleNamespace(total_trades=0)

    def fake_replay(**kwargs):
        captured["inputs"] = kwargs
        signals = [
            SimpleNamespace(timestamp_ms=900_000),   # decision at test start
            SimpleNamespace(timestamp_ms=1_800_000), # decision inside test
            SimpleNamespace(timestamp_ms=3_600_000), # decision at test end
        ]
        bars = [
            SimpleNamespace(timestamp_ms=1_800_000),
            SimpleNamespace(timestamp_ms=2_700_000),
            SimpleNamespace(timestamp_ms=3_600_000),
            SimpleNamespace(timestamp_ms=4_500_000),
        ]
        return signals, bars

    monkeypatch.setattr(walk_forward, "DirectionalBacktester", FakeBacktester)
    monkeypatch.setattr(walk_forward, "build_raw_candle_replay", fake_replay)

    result = walk_forward.run_walk_forward(
        symbol="BTC/USDT", market_type="spot",
        candles_4h=[[1, 1, 1, 1, 1, 1], [4_500_000, 1, 1, 1, 1, 1]],
        candles_1h=[[1, 1, 1, 1, 1, 1], [4_500_000, 1, 1, 1, 1, 1]],
        candles_15m=[[1, 1, 1, 1, 1, 1], [4_500_000, 1, 1, 1, 1, 1]],
        folds=[_fold()],
    )

    assert len(result) == 1
    assert result[0].generated_signal_count == 2
    assert result[0].replay_bar_count == 3
    assert [s.timestamp_ms for s in captured["signals"]] == [900_000, 1_800_000]
    assert [b.timestamp_ms for b in captured["bars"]] == [1_800_000, 2_700_000, 3_600_000]
    assert all(row[0] < 4_500_000 for row in captured["inputs"]["candles_4h"])
    assert result[0].test_window_ms == (1_800_000, 4_500_000)


def test_walk_forward_requires_folds():
    with pytest.raises(ValueError, match="at least one"):
        walk_forward.run_walk_forward(
            symbol="BTC/USDT", market_type="spot",
            candles_4h=[], candles_1h=[], candles_15m=[], folds=[],
        )
