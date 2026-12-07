import math

from directional_backtest import (
    BacktestBar, BacktestConfig, BacktestSignal, DirectionalBacktester,
)
from directional_regime import MarketRegime


def _config(**overrides):
    values = dict(
        initial_equity_usdt=1000, risk_pct=0.01, max_trade_risk_usdt=10,
        max_daily_loss_usdt=10, allocation_cap_usdt=50,
        fee_pct_per_side=0.1, slippage_pct_per_side=0.0,
        quantity_step=0.01, minimum_quantity=0.01,
        minimum_notional_usdt=1, tp1_fraction=None,
        trailing_buffer_atr=0.5, funding_buffer_pct=0.0, max_holding_bars=20,
    )
    values.update(overrides)
    return BacktestConfig(**values)


def _signal(side="LONG", market_type="spot", **overrides):
    values = dict(
        timestamp_ms=1000, symbol="BTC/USDT", side=side,
        market_type=market_type, entry_reference=100,
        initial_stop=95 if side == "LONG" else 105,
        tp1_price=110 if side == "LONG" else 90,
        tp2_price=115 if side == "LONG" else 85,
        contract_multiplier=1,
    )
    values.update(overrides)
    return BacktestSignal(**values)


def _bar(ts, open_, high, low, close, **overrides):
    values = dict(
        timestamp_ms=ts, open=open_, high=high, low=low, close=close,
        atr_1h=1, swing_low_1h=104, swing_high_1h=96,
        regime=MarketRegime.BULLISH_STRONG, funding_rate_pct=0,
    )
    values.update(overrides)
    return BacktestBar(**values)


def test_backtest_assumes_stop_before_target_when_both_touch_same_bar():
    report = DirectionalBacktester(_config()).run(
        [_signal()], {"BTC/USDT": [_bar(2000, 100, 116, 94, 110)]}
    )
    trade = report.trades[0]
    assert trade.exit_reason == "stop_loss"
    assert trade.exit_price == 95
    assert trade.net_pnl_usdt < 0
    assert report.total_trades == 1


def test_backtest_models_partial_tp1_fees_and_tp2():
    report = DirectionalBacktester(_config(tp1_fraction=0.5)).run(
        [_signal()],
        {"BTC/USDT": [
            _bar(2000, 100, 111, 99, 110),
            _bar(3000, 110, 116, 109, 115),
        ]},
    )
    trade = report.trades[0]
    assert trade.exit_reason == "tp2"
    assert trade.fees_usdt > 0
    assert trade.gross_pnl_usdt > 0
    assert trade.net_pnl_usdt < trade.gross_pnl_usdt


def test_backtest_activates_monotonic_trailing_and_exits_on_trailing_stop():
    report = DirectionalBacktester(_config()).run(
        [_signal()],
        {"BTC/USDT": [
            _bar(2000, 100, 111, 99, 110, swing_low_1h=105),
            _bar(3000, 109, 110, 104, 106, swing_low_1h=105),
        ]},
    )
    trade = report.trades[0]
    assert trade.exit_reason == "stop_loss"
    assert trade.exit_price == 104.5


def test_backtest_accounts_for_positive_short_funding():
    report = DirectionalBacktester(_config()).run(
        [_signal("SHORT", "linear_perpetual")],
        {"BTC/USDT": [
            _bar(2000, 100, 101, 89, 90, regime=MarketRegime.BEARISH_STRONG, funding_rate_pct=0.1)
        ]},
    )
    assert report.trades[0].funding_usdt > 0
    assert report.trades[0].net_pnl_usdt > 0


def test_backtest_skips_below_minimum_and_reports_drawdown_metrics():
    report = DirectionalBacktester(_config(minimum_notional_usdt=100)).run(
        [_signal()], {"BTC/USDT": [_bar(2000, 100, 101, 99, 100)]}
    )
    assert report.total_trades == 0
    assert report.skipped_signals[0][1] == "below_exchange_minimum"
    assert report.win_rate_pct == 0
    assert report.expectancy_usdt == 0
    assert report.max_drawdown_pct == 0


def test_backtest_rejects_invalid_market_side_and_empty_forward_data():
    report = DirectionalBacktester(_config()).run(
        [
            _signal("SHORT", "spot"),
            _signal(timestamp_ms=5000),
        ],
        {"BTC/USDT": [_bar(2000, 100, 101, 99, 100)]},
    )
    assert [reason for _, reason in report.skipped_signals] == [
        "unsupported_market_side", "no_forward_bars"
    ]



def test_backtest_does_not_overlap_positions_in_sequential_portfolio_mode():
    report = DirectionalBacktester(_config()).run(
        [_signal(), _signal(timestamp_ms=2500)],
        {"BTC/USDT": [
            _bar(2000, 100, 111, 99, 110),
            _bar(3000, 110, 116, 109, 115),
            _bar(4000, 115, 116, 114, 115),
        ]},
    )
    assert report.total_trades == 1
    assert report.skipped_signals == (("BTC/USDT", "portfolio_position_already_open"),)



def test_backtest_rejects_non_monotonic_historical_bars():
    report = DirectionalBacktester(_config()).run(
        [_signal()],
        {"BTC/USDT": [
            _bar(3000, 100, 101, 99, 100),
            _bar(2000, 100, 101, 99, 100),
        ]},
    )
    assert report.total_trades == 0
    assert report.skipped_signals == (
        ("BTC/USDT", "non_monotonic_historical_timestamps"),
    )


def test_backtest_rejects_duplicate_historical_bar_timestamps():
    report = DirectionalBacktester(_config()).run(
        [_signal()],
        {"BTC/USDT": [
            _bar(2000, 100, 101, 99, 100),
            _bar(2000, 100, 101, 99, 100),
        ]},
    )
    assert report.total_trades == 0
    assert report.skipped_signals == (
        ("BTC/USDT", "non_monotonic_historical_timestamps"),
    )


def test_backtest_rejects_invalid_structure_levels():
    report = DirectionalBacktester(_config()).run(
        [_signal()],
        {"BTC/USDT": [
            _bar(2000, 100, 111, 99, 110, swing_low_1h=float("nan"))
        ]},
    )
    assert report.total_trades == 0
    assert report.skipped_signals[0][1] == "invalid_historical_bar"



def test_backtest_reports_long_short_expectancy_and_pre_tp1_stop_out_rate():
    long_signal = _signal(timestamp_ms=1000)
    short_signal = _signal(
        "SHORT", "linear_perpetual", timestamp_ms=3000,
        initial_stop=105, tp1_price=90, tp2_price=None,
    )
    bars = [
        _bar(2000, 100, 101, 94, 96),
        _bar(
            4000, 100, 101, 89, 90,
            regime=MarketRegime.BEARISH_STRONG,
            swing_high_1h=99,
        ),
    ]
    report = DirectionalBacktester(_config()).run(
        [long_signal, short_signal], {"BTC/USDT": bars}
    )

    long_stats = report.side_metrics["LONG"]
    short_stats = report.side_metrics["SHORT"]
    assert long_stats["trade_count"] == 1
    assert long_stats["pre_tp1_stop_out_count"] == 1
    assert long_stats["pre_tp1_stop_out_rate_pct"] == 100
    assert long_stats["expectancy_usdt"] < 0
    assert short_stats["trade_count"] == 1
    assert short_stats["pre_tp1_stop_out_count"] == 0
    assert short_stats["expectancy_usdt"] > 0
