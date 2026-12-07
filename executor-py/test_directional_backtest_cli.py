import csv
import json

from directional_backtest_cli import load_backtest_csv, report_to_dict
from directional_backtest import BacktestConfig, DirectionalBacktester
from directional_regime import MarketRegime


def test_csv_loader_and_json_report(tmp_path):
    signals = tmp_path / "signals.csv"
    bars = tmp_path / "bars.csv"
    signals.write_text(
        "timestamp_ms,symbol,side,market_type,entry_reference,initial_stop,tp1_price,tp2_price,contract_multiplier\n"
        "1000,BTC/USDT,LONG,spot,100,95,110,115,1\n",
        encoding="utf-8",
    )
    bars.write_text(
        "timestamp_ms,symbol,open,high,low,close,atr_1h,swing_low_1h,swing_high_1h,regime,funding_rate_pct\n"
        "2000,BTC/USDT,100,111,99,110,1,104,106,BULLISH_STRONG,0\n",
        encoding="utf-8",
    )
    parsed_signals, parsed_bars = load_backtest_csv(str(signals), str(bars))
    assert parsed_signals[0].symbol == "BTC/USDT"
    assert parsed_bars["BTC/USDT"][0].regime == MarketRegime.BULLISH_STRONG
    report = DirectionalBacktester(BacktestConfig(
        initial_equity_usdt=1000, risk_pct=0.01, max_trade_risk_usdt=10,
        max_daily_loss_usdt=10, fee_pct_per_side=0.1,
        slippage_pct_per_side=0.0, allocation_cap_usdt=50,
        quantity_step=0.01, minimum_quantity=0.01,
        minimum_notional_usdt=1, trailing_buffer_atr=0.5, funding_buffer_pct=0.0,
    )).run(parsed_signals, parsed_bars)
    output = report_to_dict(report)
    assert output["total_trades"] == 1
    assert output["side_metrics"]["LONG"]["trade_count"] == 1
    assert output["side_metrics"]["SHORT"]["trade_count"] == 0
    assert "pre-TP1 stop-out proxy" in output["failed_breakout_definition"]
    assert json.loads(json.dumps(output))["total_trades"] == 1
