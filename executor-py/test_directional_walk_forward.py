from types import SimpleNamespace

import pytest

import directional_walk_forward as walk_forward
from directional_backtest import BacktestConfig, BacktestReport, BacktestTrade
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



def test_parameter_sensitivity_runs_each_frozen_variant_on_same_fold(monkeypatch):
    calls = []

    class FakeBacktester:
        def __init__(self, config):
            self.config = config

        def run(self, signals, bars_by_symbol):
            calls.append(self.config.risk_pct)
            return SimpleNamespace(total_trades=0)

    monkeypatch.setattr(walk_forward, "DirectionalBacktester", FakeBacktester)
    monkeypatch.setattr(
        walk_forward, "build_raw_candle_replay",
        lambda **_kwargs: ([], []),
    )
    fold = _fold()
    variants = [
        walk_forward.ParameterSensitivityVariant(
            "baseline", _market_config(),
            RegimeThresholds(10, 15, 25, 10), _backtest_config(),
        ),
        walk_forward.ParameterSensitivityVariant(
            "lower-risk", _market_config(),
            RegimeThresholds(10, 15, 25, 10),
            _backtest_config_with_risk(0.005),
        ),
    ]

    results = walk_forward.run_parameter_sensitivity(
        symbol="BTC/USDT", market_type="spot",
        candles_4h=[[1, 1, 1, 1, 1, 1]],
        candles_1h=[[1, 1, 1, 1, 1, 1]],
        candles_15m=[[1, 1, 1, 1, 1, 1]],
        folds=[fold], variants=variants,
    )

    assert [item.variant_id for item in results] == ["baseline", "lower-risk"]
    assert len(results[0].fold_results) == len(results[1].fold_results) == 1
    assert calls == [0.01, 0.005]


def _backtest_config_with_risk(risk_pct):
    return BacktestConfig(
        initial_equity_usdt=1000, risk_pct=risk_pct, max_trade_risk_usdt=10,
        max_daily_loss_usdt=10, fee_pct_per_side=0.1,
        slippage_pct_per_side=0.05, quantity_step=0.001,
        minimum_quantity=0.001, minimum_notional_usdt=5,
        trailing_buffer_atr=0.5, funding_buffer_pct=0,
    )


def test_parameter_sensitivity_rejects_duplicate_variant_ids():
    variant = walk_forward.ParameterSensitivityVariant(
        "same", _market_config(), RegimeThresholds(10, 15, 25, 10),
        _backtest_config(),
    )
    with pytest.raises(ValueError, match="IDs must be unique"):
        walk_forward.run_parameter_sensitivity(
            symbol="BTC/USDT", market_type="spot",
            candles_4h=[], candles_1h=[], candles_15m=[],
            folds=[_fold()], variants=[variant, variant],
        )



def test_walk_forward_serializer_aggregates_long_short_oos_and_failed_breakout_metrics():
    trade = BacktestTrade(
        symbol="BTC/USDT", side="LONG", entry_timestamp_ms=2000,
        exit_timestamp_ms=3000, entry_price=100, exit_price=95,
        quantity=0.1, gross_pnl_usdt=-0.5, fees_usdt=0.02,
        funding_usdt=0, net_pnl_usdt=-0.52, risk_budget_usdt=1,
        exit_reason="stop_loss", bars_held=1, tp1_reached=False,
    )
    report = BacktestReport(
        initial_equity_usdt=1000, ending_equity_usdt=999.48,
        trades=(trade,), skipped_signals=(), max_drawdown_pct=0.052,
    )
    fold = walk_forward.WalkForwardFoldResult(
        fold_id="fold-1", train_window_ms=(100, 200),
        validation_window_ms=(200, 300), test_window_ms=(300, 400),
        generated_signal_count=1, replay_bar_count=2,
        frozen_market_config={}, frozen_regime_thresholds={}, report=report,
    )

    output = walk_forward.walk_forward_results_to_dict([fold])

    assert output["mode"] == "walk_forward_out_of_sample"
    assert output["fold_count"] == 1
    assert output["aggregate_test_metrics"]["LONG"]["trade_count"] == 1
    assert output["aggregate_test_metrics"]["LONG"]["pre_tp1_stop_out_count"] == 1
    assert output["aggregate_test_metrics"]["SHORT"]["trade_count"] == 0
