"""Leakage-aware rolling out-of-sample evaluation for Directional v1.

Fold parameters are supplied frozen by the caller. This module evaluates them
on the fold's test window; it does not optimize parameters on test data.
"""
from dataclasses import asdict, dataclass, replace
import math
from typing import Mapping, Optional, Sequence, Tuple

from directional_backtest import BacktestConfig, DirectionalBacktester
from directional_market_data import DirectionalMarketDataConfig
from directional_raw_backtest import TIMEFRAME_MS, build_raw_candle_replay
from directional_regime import RegimeThresholds


@dataclass(frozen=True)
class WalkForwardFold:
    fold_id: str
    train_start_ms: int
    train_end_ms: int
    validation_start_ms: int
    validation_end_ms: int
    test_start_ms: int
    test_end_ms: int
    market_config: DirectionalMarketDataConfig
    regime_thresholds: RegimeThresholds
    backtest_config: BacktestConfig

    def __post_init__(self):
        if not self.fold_id.strip():
            raise ValueError("walk-forward fold_id is required")
        windows = (
            self.train_start_ms, self.train_end_ms,
            self.validation_start_ms, self.validation_end_ms,
            self.test_start_ms, self.test_end_ms,
        )
        if any(not isinstance(value, int) or value <= 0 for value in windows):
            raise ValueError("walk-forward boundaries must be positive integer milliseconds")
        if not (
            self.train_start_ms < self.train_end_ms
            <= self.validation_start_ms < self.validation_end_ms
            <= self.test_start_ms < self.test_end_ms
        ):
            raise ValueError(
                "walk-forward windows must be chronological and non-overlapping"
            )


@dataclass(frozen=True)
class WalkForwardFoldResult:
    fold_id: str
    train_window_ms: Tuple[int, int]
    validation_window_ms: Tuple[int, int]
    test_window_ms: Tuple[int, int]
    generated_signal_count: int
    replay_bar_count: int
    frozen_market_config: Mapping[str, object]
    frozen_regime_thresholds: Mapping[str, object]
    report: object


def run_walk_forward(
    *,
    symbol: str,
    market_type: str,
    candles_4h: Sequence[Sequence[float]],
    candles_1h: Sequence[Sequence[float]],
    candles_15m: Sequence[Sequence[float]],
    folds: Sequence[WalkForwardFold],
    contract_multiplier: float = 1.0,
    funding_rate_pct_by_15m_timestamp: Optional[Mapping[int, float]] = None,
    cost_per_unit_provider=None,
):
    """Run independent, chronological test windows with frozen per-fold settings.

    Historical bars before test_start remain available as indicator warmup.
    Inputs at/after test_end are excluded. Only signals whose 15M decision
    candle closes inside the test window are evaluated; only test-window bars
    are passed to the event-driven backtester.
    """
    if not folds:
        raise ValueError("at least one walk-forward fold is required")
    ordered = sorted(folds, key=lambda fold: fold.test_start_ms)
    if list(folds) != ordered:
        raise ValueError("walk-forward folds must be supplied in test chronological order")
    for previous, current in zip(ordered, ordered[1:]):
        if current.test_start_ms < previous.test_end_ms:
            raise ValueError("walk-forward test windows must not overlap")

    results = []
    for fold in ordered:
        end_ms = fold.test_end_ms
        historical_4h = [row for row in candles_4h if int(row[0]) < end_ms]
        historical_1h = [row for row in candles_1h if int(row[0]) < end_ms]
        historical_15m = [row for row in candles_15m if int(row[0]) < end_ms]
        funding = None
        if funding_rate_pct_by_15m_timestamp is not None:
            funding = {
                timestamp: rate for timestamp, rate in funding_rate_pct_by_15m_timestamp.items()
                if timestamp < end_ms
            }

        signals, bars = build_raw_candle_replay(
            symbol=symbol,
            market_type=market_type,
            candles_4h=historical_4h,
            candles_1h=historical_1h,
            candles_15m=historical_15m,
            market_config=fold.market_config,
            regime_thresholds=fold.regime_thresholds,
            contract_multiplier=contract_multiplier,
            funding_rate_pct_by_15m_timestamp=funding,
            cost_per_unit_provider=cost_per_unit_provider,
        )
        # Signal timestamps identify the open of the 15M decision candle.
        # Its close/decision time is one complete 15M interval later.
        test_signals = [
            signal for signal in signals
            if fold.test_start_ms
            <= signal.timestamp_ms + TIMEFRAME_MS["15m"]
            < fold.test_end_ms
        ]
        test_bars = [
            bar for bar in bars
            if fold.test_start_ms <= bar.timestamp_ms < fold.test_end_ms
        ]
        report = DirectionalBacktester(fold.backtest_config).run(
            test_signals, {symbol: test_bars}
        )
        results.append(WalkForwardFoldResult(
            fold_id=fold.fold_id,
            train_window_ms=(fold.train_start_ms, fold.train_end_ms),
            validation_window_ms=(fold.validation_start_ms, fold.validation_end_ms),
            test_window_ms=(fold.test_start_ms, fold.test_end_ms),
            generated_signal_count=len(test_signals),
            replay_bar_count=len(test_bars),
            frozen_market_config=asdict(fold.market_config),
            frozen_regime_thresholds=asdict(fold.regime_thresholds),
            report=report,
        ))
    return tuple(results)



@dataclass(frozen=True)
class ParameterSensitivityVariant:
    variant_id: str
    market_config: DirectionalMarketDataConfig
    regime_thresholds: RegimeThresholds
    backtest_config: BacktestConfig

    def __post_init__(self):
        if not self.variant_id.strip():
            raise ValueError("sensitivity variant_id is required")


@dataclass(frozen=True)
class ParameterSensitivityResult:
    variant_id: str
    fold_results: Tuple[WalkForwardFoldResult, ...]


def run_parameter_sensitivity(
    *,
    symbol: str,
    market_type: str,
    candles_4h: Sequence[Sequence[float]],
    candles_1h: Sequence[Sequence[float]],
    candles_15m: Sequence[Sequence[float]],
    folds: Sequence[WalkForwardFold],
    variants: Sequence[ParameterSensitivityVariant],
    contract_multiplier: float = 1.0,
    funding_rate_pct_by_15m_timestamp: Optional[Mapping[int, float]] = None,
    cost_per_unit_provider=None,
):
    """Evaluate caller-supplied parameter variants on identical test folds.

    This is a robustness comparison only. It does not select a winning variant
    or optimize against the test windows.
    """
    if not variants:
        raise ValueError("at least one parameter sensitivity variant is required")
    ids = [variant.variant_id for variant in variants]
    if len(set(ids)) != len(ids):
        raise ValueError("parameter sensitivity variant IDs must be unique")
    if not folds:
        raise ValueError("at least one walk-forward fold is required")

    results = []
    for variant in variants:
        variant_folds = [
            replace(
                fold,
                market_config=variant.market_config,
                regime_thresholds=variant.regime_thresholds,
                backtest_config=variant.backtest_config,
            )
            for fold in folds
        ]
        fold_results = run_walk_forward(
            symbol=symbol,
            market_type=market_type,
            candles_4h=candles_4h,
            candles_1h=candles_1h,
            candles_15m=candles_15m,
            folds=variant_folds,
            contract_multiplier=contract_multiplier,
            funding_rate_pct_by_15m_timestamp=funding_rate_pct_by_15m_timestamp,
            cost_per_unit_provider=cost_per_unit_provider,
        )
        results.append(ParameterSensitivityResult(variant.variant_id, fold_results))
    return tuple(results)


def walk_forward_results_to_dict(results: Sequence[WalkForwardFoldResult]):
    """Serialize fold-level and pooled out-of-sample LONG/SHORT diagnostics."""
    folds_payload = []
    all_trades = []
    for result in results:
        trades = list(result.report.trades)
        all_trades.extend(trades)
        folds_payload.append({
            "fold_id": result.fold_id,
            "train_window_ms": result.train_window_ms,
            "validation_window_ms": result.validation_window_ms,
            "test_window_ms": result.test_window_ms,
            "generated_signal_count": result.generated_signal_count,
            "replay_bar_count": result.replay_bar_count,
            "side_metrics": result.report.side_metrics,
            "net_pnl_usdt": result.report.net_pnl_usdt,
            "max_drawdown_pct": result.report.max_drawdown_pct,
        })

    aggregate = {}
    for side in ("LONG", "SHORT"):
        trades = [trade for trade in all_trades if trade.side == side]
        wins = sum(trade.net_pnl_usdt for trade in trades if trade.net_pnl_usdt > 0)
        losses = -sum(trade.net_pnl_usdt for trade in trades if trade.net_pnl_usdt < 0)
        failed = sum(
            1 for trade in trades
            if trade.exit_reason == "stop_loss" and not trade.tp1_reached
        )
        count = len(trades)
        profit_factor = wins / losses if losses else (math.inf if wins else 0.0)
        aggregate[side] = {
            "trade_count": count,
            "win_rate_pct": (
                sum(1 for trade in trades if trade.net_pnl_usdt > 0) / count * 100
                if count else 0.0
            ),
            "profit_factor": profit_factor if math.isfinite(profit_factor) else None,
            "expectancy_usdt": (
                sum(trade.net_pnl_usdt for trade in trades) / count if count else 0.0
            ),
            "net_pnl_usdt": sum(trade.net_pnl_usdt for trade in trades),
            "pre_tp1_stop_out_count": failed,
            "pre_tp1_stop_out_rate_pct": failed / count * 100 if count else 0.0,
        }

    return {
        "mode": "walk_forward_out_of_sample",
        "fold_count": len(folds_payload),
        "folds": folds_payload,
        "aggregate_test_metrics": aggregate,
        "failed_breakout_definition": (
            "stop-loss exit before TP1; conservative pre-TP1 stop-out proxy, "
            "not a pure market-structure false-breakout label"
        ),
    }
