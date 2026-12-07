"""CSV-driven command line interface for the offline directional backtester."""

import argparse
import csv
from dataclasses import asdict
import json
import math
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

from directional_backtest import (
    BacktestBar, BacktestConfig, BacktestSignal, DirectionalBacktester,
)
from directional_regime import MarketRegime


def _optional_float(row, key):
    value = row.get(key)
    return None if value in (None, "") else float(value)


def load_backtest_csv(
    signals_path: str, bars_path: str
) -> Tuple[List[BacktestSignal], Dict[str, List[BacktestBar]]]:
    signals = []
    with Path(signals_path).open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            signals.append(BacktestSignal(
                timestamp_ms=int(row["timestamp_ms"]),
                symbol=row["symbol"].strip(),
                side=row["side"].strip().upper(),
                market_type=row["market_type"].strip().lower(),
                entry_reference=float(row["entry_reference"]),
                initial_stop=float(row["initial_stop"]),
                tp1_price=float(row["tp1_price"]),
                tp2_price=_optional_float(row, "tp2_price"),
                contract_multiplier=float(row.get("contract_multiplier") or 1.0),
            ))

    bars: Dict[str, List[BacktestBar]] = {}
    with Path(bars_path).open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            symbol = row["symbol"].strip()
            bars.setdefault(symbol, []).append(BacktestBar(
                timestamp_ms=int(row["timestamp_ms"]),
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                atr_1h=float(row["atr_1h"]),
                swing_low_1h=_optional_float(row, "swing_low_1h"),
                swing_high_1h=_optional_float(row, "swing_high_1h"),
                regime=MarketRegime(row["regime"].strip().upper()),
                funding_rate_pct=float(row.get("funding_rate_pct") or 0.0),
            ))
    return signals, bars


def report_to_dict(report):
    profit_factor = report.profit_factor
    return {
        "initial_equity_usdt": report.initial_equity_usdt,
        "ending_equity_usdt": report.ending_equity_usdt,
        "net_pnl_usdt": report.net_pnl_usdt,
        "total_trades": report.total_trades,
        "win_rate_pct": report.win_rate_pct,
        "profit_factor": profit_factor if math.isfinite(profit_factor) else None,
        "expectancy_usdt": report.expectancy_usdt,
        "side_metrics": report.side_metrics,
        "failed_breakout_definition": (
            "trade stopped at initial/trailing stop before TP1 was reached; "
            "conservative pre-TP1 stop-out proxy, not a pure market-structure label"
        ),
        "max_drawdown_pct": report.max_drawdown_pct,
        "skipped_signals": [
            {"symbol": symbol, "reason": reason}
            for symbol, reason in report.skipped_signals
        ],
        "trades": [asdict(trade) for trade in report.trades],
    }


def main(argv: Sequence[str] = None) -> int:
    parser = argparse.ArgumentParser(description="Offline Directional Trading v1 backtest")
    parser.add_argument("--signals", required=True, help="CSV of validated signal events")
    parser.add_argument("--bars", required=True, help="CSV of chronological OHLCV/structure bars")
    parser.add_argument("--initial-equity-usdt", type=float, required=True)
    parser.add_argument("--risk-pct", type=float, required=True)
    parser.add_argument("--max-trade-risk-usdt", type=float, required=True)
    parser.add_argument("--max-daily-loss-usdt", type=float, required=True)
    parser.add_argument("--allocation-cap-usdt", type=float, default=50.0)
    parser.add_argument("--fee-pct-per-side", type=float, required=True,
                        help="Actual venue taker fee percentage per side")
    parser.add_argument("--slippage-pct-per-side", type=float, required=True,
                        help="Measured/conservative slippage percentage per side")
    parser.add_argument("--funding-buffer-pct", type=float, required=True,
                        help="Conservative funding cost buffer percentage")
    parser.add_argument("--quantity-step", type=float, required=True)
    parser.add_argument("--minimum-quantity", type=float, required=True)
    parser.add_argument("--minimum-notional-usdt", type=float, required=True)
    parser.add_argument("--tp1-fraction", type=float)
    parser.add_argument("--trailing-buffer-atr", type=float, required=True,
                        help="Calibrated ATR buffer for trailing stops")
    parser.add_argument("--max-holding-bars", type=int,
                        help="Optional maximum holding bars; omitted means use all supplied bars")
    parser.add_argument("--output", help="Optional JSON output file")
    args = parser.parse_args(argv)

    signals, bars = load_backtest_csv(args.signals, args.bars)
    config = BacktestConfig(
        initial_equity_usdt=args.initial_equity_usdt,
        risk_pct=args.risk_pct,
        max_trade_risk_usdt=args.max_trade_risk_usdt,
        max_daily_loss_usdt=args.max_daily_loss_usdt,
        allocation_cap_usdt=args.allocation_cap_usdt,
        fee_pct_per_side=args.fee_pct_per_side,
        slippage_pct_per_side=args.slippage_pct_per_side,
        funding_buffer_pct=args.funding_buffer_pct,
        quantity_step=args.quantity_step,
        minimum_quantity=args.minimum_quantity,
        minimum_notional_usdt=args.minimum_notional_usdt,
        tp1_fraction=args.tp1_fraction,
        trailing_buffer_atr=args.trailing_buffer_atr,
        max_holding_bars=args.max_holding_bars,
    )
    report = report_to_dict(DirectionalBacktester(config).run(signals, bars))
    rendered = json.dumps(report, indent=2, sort_keys=True)
    if args.output:
        Path(args.output).write_text(rendered + "\n", encoding="utf-8")
    else:
        print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
