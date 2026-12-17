from types import SimpleNamespace

import pytest

import directional_optimizer as optimizer
from directional_backtest import BacktestConfig
from directional_market_data import DirectionalMarketDataConfig
from directional_regime import RegimeThresholds
from directional_walk_forward import ParameterSensitivityVariant, WalkForwardFold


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


def _fold():
    return WalkForwardFold(
        fold_id="fold-1",
        train_start_ms=100_000, train_end_ms=900_000,
        validation_start_ms=900_000, validation_end_ms=1_700_000,
        test_start_ms=1_800_000, test_end_ms=4_500_000,
        market_config=_market_config(),
        regime_thresholds=RegimeThresholds(10, 15, 25, 10),
        backtest_config=_backtest_config(),
    )


def _variant(name):
    return ParameterSensitivityVariant(
        name, _market_config(), RegimeThresholds(10, 15, 25, 10),
        _backtest_config(),
    )


def _report(*, trades=20, expectancy=1.0, profit_factor=2.0, drawdown=5.0):
    return SimpleNamespace(
        total_trades=trades, expectancy_usdt=expectancy,
        profit_factor=profit_factor, max_drawdown_pct=drawdown,
    )


def test_nested_walk_forward_selects_on_validation_and_tests_selected_once(monkeypatch):
    calls = []

    def fake_evaluate_window(**kwargs):
        window = (kwargs["window_start_ms"], kwargs["window_end_ms"])
        variant_id = kwargs["variant"].variant_id
        calls.append((variant_id, window))
        if window == (100_000, 900_000):
            return _report(expectancy=1.0)
        if window == (900_000, 1_700_000):
            return _report(expectancy=2.0 if variant_id == "good" else 0.5)
        return _report(expectancy=3.0)

    monkeypatch.setattr(optimizer, "_evaluate_window", fake_evaluate_window)
    results = optimizer.run_nested_walk_forward(
        symbol="BTC/USDT", market_type="spot",
        candles_4h=[], candles_1h=[], candles_15m=[],
        folds=[_fold()],
        variants=[_variant("bad"), _variant("good")],
        criteria=optimizer.OptimizationCriteria(min_trades=5),
    )

    assert len(results) == 1
    assert results[0].selected_variant_id == "good"
    assert results[0].selection_reason == "highest_validation_score"
    assert results[0].test_report is not None
    test_calls = [call for call in calls if call[1] == (1_800_000, 4_500_000)]
    assert test_calls == [("good", (1_800_000, 4_500_000))]


def test_nested_walk_forward_never_tests_when_no_variant_passes(monkeypatch):
    calls = []

    def fake_evaluate_window(**kwargs):
        calls.append((kwargs["variant"].variant_id, kwargs["window_start_ms"]))
        return _report(expectancy=-0.5)

    monkeypatch.setattr(optimizer, "_evaluate_window", fake_evaluate_window)
    results = optimizer.run_nested_walk_forward(
        symbol="BTC/USDT", market_type="spot",
        candles_4h=[], candles_1h=[], candles_15m=[],
        folds=[_fold()], variants=[_variant("a")],
        criteria=optimizer.OptimizationCriteria(min_trades=5),
    )
    assert results[0].selected_variant_id is None
    assert results[0].test_report is None
    assert results[0].selection_reason == "no_variant_passed_validation_criteria"
    assert all(window_start != 1_800_000 for _, window_start in calls)
    assert results[0].candidates[0].rejection_reason.startswith("expectancy_not_positive")


def test_optimization_criteria_rejects_high_drawdown_and_low_trades():
    criteria = optimizer.OptimizationCriteria(
        min_trades=10, min_expectancy_usdt=0.0,
        min_profit_factor=1.5, max_drawdown_pct=10.0,
    )
    score, passed, reason = optimizer.evaluate_report(
        _report(trades=20, expectancy=1.0, profit_factor=2.0, drawdown=5.0), criteria
    )
    assert passed and score is not None and reason is None
    assert optimizer.evaluate_report(_report(trades=3), criteria)[2].startswith(
        "insufficient_trades"
    )
    assert optimizer.evaluate_report(
        _report(profit_factor=1.2), criteria
    )[2].startswith("profit_factor_below_minimum")
    assert optimizer.evaluate_report(
        _report(drawdown=20.0), criteria
    )[2].startswith("max_drawdown_too_high")


def test_cartesian_variants_builds_named_grid():
    variants = optimizer.cartesian_variants(
        base_market=_market_config(),
        base_regime=RegimeThresholds(10, 15, 25, 10),
        base_backtest=_backtest_config(),
        overrides={
            "backtest.risk_pct": [0.01, 0.02],
            "regime.adx_weak_min": [15, 20],
        },
    )
    assert len(variants) == 4
    assert len({variant.variant_id for variant in variants}) == 4
    assert {variant.regime_thresholds.adx_weak_min for variant in variants} == {15, 20}
    assert {variant.backtest_config.risk_pct for variant in variants} == {0.01, 0.02}


def test_nested_walk_forward_rejects_bad_variants_and_overlap():
    with pytest.raises(ValueError, match="IDs must be unique"):
        optimizer.run_nested_walk_forward(
            symbol="BTC/USDT", market_type="spot",
            candles_4h=[], candles_1h=[], candles_15m=[],
            folds=[_fold()], variants=[_variant("a"), _variant("a")],
        )
    second = WalkForwardFold(
        fold_id="fold-2",
        train_start_ms=1_000_000, train_end_ms=1_500_000,
        validation_start_ms=1_500_000, validation_end_ms=1_750_000,
        test_start_ms=4_000_000, test_end_ms=5_000_000,
        market_config=_market_config(),
        regime_thresholds=RegimeThresholds(10, 15, 25, 10),
        backtest_config=_backtest_config(),
    )
    with pytest.raises(ValueError, match="must not overlap"):
        optimizer.run_nested_walk_forward(
            symbol="BTC/USDT", market_type="spot",
            candles_4h=[], candles_1h=[], candles_15m=[],
            folds=[_fold(), second], variants=[_variant("a")],
        )
