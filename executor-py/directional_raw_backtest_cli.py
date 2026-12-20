"""CLI for raw multi-timeframe OHLCV Directional v1 historical replay.

CSV files must contain candle-open UTC milliseconds and columns:
timestamp_ms,open,high,low,close,volume.
Funding CSV: timestamp_ms,funding_rate_pct.
"""
import argparse
import csv
import json
from pathlib import Path
from typing import Optional, Sequence

from directional_backtest import BacktestConfig, DirectionalBacktester
from directional_backtest_cli import report_to_dict
from directional_market_data import DirectionalMarketDataConfig
from directional_raw_backtest import build_raw_candle_replay
from directional_regime import RegimeThresholds


def _read_ohlcv_csv(path: str):
    rows = []
    with Path(path).open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        required = {"timestamp_ms", "open", "high", "low", "close", "volume"}
        if not reader.fieldnames or not required.issubset(reader.fieldnames):
            raise ValueError(
                f"{path}: CSV columns must include {', '.join(sorted(required))}"
            )
        for line_number, row in enumerate(reader, start=2):
            try:
                rows.append([
                    int(row["timestamp_ms"]), float(row["open"]),
                    float(row["high"]), float(row["low"]),
                    float(row["close"]), float(row["volume"]),
                ])
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{path}:{line_number}: invalid OHLCV value") from exc
    if not rows:
        raise ValueError(f"{path}: CSV contains no OHLCV rows")
    return rows


def _read_funding_csv(path: Optional[str]):
    if path is None:
        return None
    funding = {}
    with Path(path).open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        required = {"timestamp_ms", "funding_rate_pct"}
        if not reader.fieldnames or not required.issubset(reader.fieldnames):
            raise ValueError(
                f"{path}: CSV columns must include timestamp_ms,funding_rate_pct"
            )
        for line_number, row in enumerate(reader, start=2):
            try:
                timestamp = int(row["timestamp_ms"])
                rate = float(row["funding_rate_pct"])
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{path}:{line_number}: invalid funding value") from exc
            if timestamp in funding:
                raise ValueError(f"{path}:{line_number}: duplicate funding timestamp")
            funding[timestamp] = rate
    return funding


def build_parser():
    parser = argparse.ArgumentParser(
        description="Raw OHLCV replay through the production Directional v1 evaluator"
    )
    parser.add_argument("--symbol", required=True)
    parser.add_argument("--market-type", choices=("spot", "linear_perpetual"), required=True)
    parser.add_argument("--ohlcv-4h", required=True)
    parser.add_argument("--ohlcv-1h", required=True)
    parser.add_argument("--ohlcv-15m", required=True)
    parser.add_argument("--funding-csv", help="Required for linear_perpetual")
    parser.add_argument("--contract-multiplier", type=float, default=1.0)

    parser.add_argument("--ema-fast-period", type=int, required=True)
    parser.add_argument("--ema-slow-period", type=int, required=True)
    parser.add_argument("--adx-period", type=int, required=True)
    parser.add_argument("--atr-period", type=int, required=True)
    parser.add_argument("--slope-lookback", type=int, required=True)
    parser.add_argument("--volume-lookback", type=int, required=True)
    parser.add_argument("--minimum-volume-ratio-15m", type=float, required=True)
    parser.add_argument("--stop-buffer-atr", type=float, required=True)
    parser.add_argument("--stop-min-regime-atr", type=float, default=0.0)
    parser.add_argument("--cost-per-unit-usdt", type=float, required=True)
    parser.add_argument("--minimum-net-reward-risk", type=float, required=True)
    parser.add_argument("--candle-limit-4h", type=int, default=120)
    parser.add_argument("--candle-limit-1h", type=int, default=120)
    parser.add_argument("--candle-limit-15m", type=int, default=120)
    parser.add_argument("--candle-limit-1d", type=int, default=0)
    parser.add_argument("--daily-ema-period", type=int, default=0)
    parser.add_argument("--swing-left-bars", type=int, default=2)
    parser.add_argument("--swing-right-bars", type=int, default=2)

    parser.add_argument("--adx-sideways-max", type=float, required=True)
    parser.add_argument("--adx-weak-min", type=float, required=True)
    parser.add_argument("--adx-strong-min", type=float, required=True)
    parser.add_argument("--atr-pct-extreme-min", type=float, required=True)
    parser.add_argument("--max-extension-atr", type=float, default=0.0)

    parser.add_argument("--initial-equity-usdt", type=float, required=True)
    parser.add_argument("--risk-pct", type=float, required=True)
    parser.add_argument("--max-trade-risk-usdt", type=float, required=True)
    parser.add_argument("--max-daily-loss-usdt", type=float, required=True)
    parser.add_argument("--allocation-cap-usdt", type=float, default=50.0)
    parser.add_argument("--fee-pct-per-side", type=float, required=True)
    parser.add_argument("--slippage-pct-per-side", type=float, required=True)
    parser.add_argument("--funding-buffer-pct", type=float, required=True)
    parser.add_argument("--quantity-step", type=float, required=True)
    parser.add_argument("--minimum-quantity", type=float, required=True)
    parser.add_argument("--minimum-notional-usdt", type=float, required=True)
    parser.add_argument("--tp1-fraction", type=float)
    parser.add_argument("--trailing-buffer-atr", type=float, required=True)
    parser.add_argument("--max-holding-bars", type=int)
    parser.add_argument("--output", help="Write JSON report to this path")
    return parser


def main(argv: Sequence[str] = None) -> int:
    args = build_parser().parse_args(argv)
    funding = _read_funding_csv(args.funding_csv)
    if args.market_type == "linear_perpetual" and funding is None:
        raise ValueError("--funding-csv is required for linear_perpetual replay")

    market_config = DirectionalMarketDataConfig(
        ema_fast_period=args.ema_fast_period,
        ema_slow_period=args.ema_slow_period,
        adx_period=args.adx_period,
        atr_period=args.atr_period,
        slope_lookback=args.slope_lookback,
        volume_lookback=args.volume_lookback,
        minimum_volume_ratio_15m=args.minimum_volume_ratio_15m,
        stop_buffer_atr=args.stop_buffer_atr,
        stop_min_regime_atr=args.stop_min_regime_atr,
        cost_per_unit_usdt=args.cost_per_unit_usdt,
        minimum_net_reward_risk=args.minimum_net_reward_risk,
        candle_limit_4h=args.candle_limit_4h,
        candle_limit_1h=args.candle_limit_1h,
        candle_limit_15m=args.candle_limit_15m,
        candle_limit_1d=args.candle_limit_1d,
        daily_ema_period=args.daily_ema_period,
        swing_left_bars=args.swing_left_bars,
        swing_right_bars=args.swing_right_bars,
    )
    thresholds = RegimeThresholds(
        adx_sideways_max=args.adx_sideways_max,
        adx_weak_min=args.adx_weak_min,
        adx_strong_min=args.adx_strong_min,
        atr_pct_extreme_min=args.atr_pct_extreme_min,
        max_extension_atr=args.max_extension_atr,
    )
    backtest_config = BacktestConfig(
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

    candles_4h = _read_ohlcv_csv(args.ohlcv_4h)
    candles_1h = _read_ohlcv_csv(args.ohlcv_1h)
    candles_15m = _read_ohlcv_csv(args.ohlcv_15m)
    signals, bars = build_raw_candle_replay(
        symbol=args.symbol,
        market_type=args.market_type,
        candles_4h=candles_4h,
        candles_1h=candles_1h,
        candles_15m=candles_15m,
        market_config=market_config,
        regime_thresholds=thresholds,
        contract_multiplier=args.contract_multiplier,
        funding_rate_pct_by_15m_timestamp=funding,
    )
    report = DirectionalBacktester(backtest_config).run(
        signals, {args.symbol: bars}
    )
    result = {
        "mode": "raw_ohlcv_production_evaluator_replay",
        "symbol": args.symbol,
        "market_type": args.market_type,
        "input_bar_counts": {
            "4h": len(candles_4h),
            "1h": len(candles_1h),
            "15m": len(candles_15m),
        },
        "generated_signal_count": len(signals),
        "replay_bar_count": len(bars),
        "report": report_to_dict(report),
    }
    rendered = json.dumps(result, indent=2, sort_keys=True)
    if args.output:
        Path(args.output).write_text(rendered + "\n", encoding="utf-8")
    else:
        print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
