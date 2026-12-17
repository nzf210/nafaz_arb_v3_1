from directional_backtest import BacktestBar, BacktestSignal
from directional_portfolio_backtest import (
    DirectionalPortfolioBacktester, PortfolioBacktestConfig,
)
from directional_regime import MarketRegime


def _config(**overrides):
    values = dict(
        initial_equity_usdt=1000, risk_pct=0.01, max_trade_risk_usdt=10,
        max_daily_loss_usdt=10, allocation_cap_usdt=50,
        fee_pct_per_side=0.1, slippage_pct_per_side=0.0,
        quantity_step=0.01, minimum_quantity=0.01,
        minimum_notional_usdt=1, tp1_fraction=None,
        trailing_buffer_atr=0.5, funding_buffer_pct=0.0,
        max_holding_bars=20, max_open_positions=3,
        max_entries_per_day=8, min_seconds_between_entries=0.0,
        symbol_cooldown_seconds=0.0,
    )
    values.update(overrides)
    return PortfolioBacktestConfig(**values)


def _signal(symbol="BTC/USDT", ts=1000, **overrides):
    values = dict(
        timestamp_ms=ts, symbol=symbol, side="LONG", market_type="spot",
        entry_reference=100, initial_stop=95, tp1_price=110,
        tp2_price=115, contract_multiplier=1,
    )
    values.update(overrides)
    return BacktestSignal(**values)


def _bar(ts, open_=100, high=101, low=99, close=100, **overrides):
    values = dict(
        timestamp_ms=ts, open=open_, high=high, low=low, close=close,
        atr_1h=1, swing_low_1h=None, swing_high_1h=None,
        regime=MarketRegime.BULLISH_STRONG, funding_rate_pct=0,
    )
    values.update(overrides)
    return BacktestBar(**values)


def test_portfolio_backtest_allows_concurrent_positions_up_to_limit():
    bars = {
        "BTC/USDT": [
            _bar(2000, 100, 101, 99, 100),
            _bar(3000, 100, 116, 99, 115),
        ],
        "ETH/USDT": [
            _bar(2000, 100, 101, 99, 100),
            _bar(3000, 100, 116, 99, 115),
        ],
    }
    report = DirectionalPortfolioBacktester(_config()).run(
        [_signal("BTC/USDT"), _signal("ETH/USDT", ts=1100)], bars
    )
    assert report.total_trades == 2
    assert report.skipped_signals == ()
    assert {trade.symbol for trade in report.trades} == {"BTC/USDT", "ETH/USDT"}


def test_portfolio_backtest_enforces_max_open_positions():
    report = DirectionalPortfolioBacktester(_config(max_open_positions=1)).run(
        [_signal("BTC/USDT"), _signal("ETH/USDT", ts=1100)],
        {
            "BTC/USDT": [_bar(2000), _bar(3000)],
            "ETH/USDT": [_bar(2000), _bar(3000)],
        },
    )
    assert report.total_trades == 1
    assert ("ETH/USDT", "max_open_positions_reached") in report.skipped_signals


def test_portfolio_backtest_enforces_global_rate_and_daily_entry_caps():
    signals = [_signal("BTC/USDT"), _signal("ETH/USDT", ts=1100)]
    bars = {
        "BTC/USDT": [_bar(2000), _bar(3000)],
        "ETH/USDT": [_bar(2000), _bar(3000)],
    }
    rate_report = DirectionalPortfolioBacktester(
        _config(min_seconds_between_entries=300.0)
    ).run(signals, bars)
    assert ("ETH/USDT", "global_entry_rate_limited") in rate_report.skipped_signals

    day_report = DirectionalPortfolioBacktester(
        _config(max_entries_per_day=1)
    ).run(signals, bars)
    assert ("ETH/USDT", "max_entries_per_day_reached") in day_report.skipped_signals


def test_portfolio_backtest_applies_symbol_cooldown_after_close():
    signals = [
        _signal("BTC/USDT", ts=1000),
        _signal("BTC/USDT", ts=3500),
    ]
    bars = {
        "BTC/USDT": [
            _bar(2000, 100, 116, 99, 115),
            _bar(4000, 100, 101, 99, 100),
        ],
    }
    report = DirectionalPortfolioBacktester(
        _config(symbol_cooldown_seconds=1800.0)
    ).run(signals, bars)
    assert report.total_trades == 1
    assert ("BTC/USDT", "symbol_cooldown") in report.skipped_signals


def test_portfolio_backtest_profit_lock_moves_stop_above_entry_after_tp1():
    report = DirectionalPortfolioBacktester(
        _config(tp1_fraction=None)
    ).run(
        [_signal(tp2_price=1000)],
        {"BTC/USDT": [
            _bar(2000, 100, 111, 99, 110),
            _bar(3000, 104, 105, 102, 103),
        ]},
    )
    trade = report.trades[0]
    assert trade.exit_reason == "stop_loss"
    assert trade.exit_price == 102.5
    assert trade.net_pnl_usdt > 0


def test_portfolio_backtest_does_not_exit_long_on_sideways_regime():
    report = DirectionalPortfolioBacktester(_config()).run(
        [_signal(tp2_price=1000)],
        {"BTC/USDT": [
            _bar(2000, 100, 101, 99, 100),
            _bar(3000, 100, 101, 99, 100, regime=MarketRegime.SIDEWAYS),
        ]},
    )
    trade = report.trades[0]
    assert trade.exit_reason == "end_of_data"


def test_portfolio_backtest_charges_spread_as_adverse_execution_cost():
    signals = [_signal(tp2_price=1000)]
    bars = {"BTC/USDT": [_bar(2000, 100, 101, 99, 100)]}
    no_spread = DirectionalPortfolioBacktester(_config()).run(signals, bars)
    with_spread = DirectionalPortfolioBacktester(
        _config(spread_pct_per_side=0.1)
    ).run(signals, bars)
    assert with_spread.trades[0].entry_price > no_spread.trades[0].entry_price
    assert with_spread.trades[0].net_pnl_usdt < no_spread.trades[0].net_pnl_usdt
