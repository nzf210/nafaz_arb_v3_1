"""Leakage-safe nested walk-forward parameter selection for Directional v1.

Candidates are evaluated on each fold's train and validation windows. The
winner is chosen strictly from validation metrics against robust criteria, then
the selected frozen configuration is evaluated ONCE on the test window. Test
data is never inspected during selection.
"""

from dataclasses import asdict, dataclass, replace
import math
from typing import Mapping, Optional, Sequence, Tuple

from directional_backtest import BacktestConfig, DirectionalBacktester
from directional_market_data import DirectionalMarketDataConfig
from directional_raw_backtest import TIMEFRAME_MS, build_raw_candle_replay
from directional_regime import RegimeThresholds
from directional_walk_forward import ParameterSensitivityVariant, WalkForwardFold


@dataclass(frozen=True)
class OptimizationCriteria:
    min_trades: int = 10
    min_expectancy_usdt: float = 0.0
    min_profit_factor: float = 1.0
    max_drawdown_pct: float = 100.0

    def __post_init__(self):
        if self.min_trades < 0:
            raise ValueError("min_trades must be >= 0")
        for name, value in (
            ("min_expectancy_usdt", self.min_expectancy_usdt),
            ("min_profit_factor", self.min_profit_factor),
            ("max_drawdown_pct", self.max_drawdown_pct),
        ):
            if not math.isfinite(value):
                raise ValueError(f"{name} must be finite")
        if self.max_drawdown_pct <= 0:
            raise ValueError("max_drawdown_pct must be > 0")


@dataclass(frozen=True)
class CandidateEvaluation:
    variant_id: str
    train_report: object
    validation_report: object
    validation_score: Optional[float]
    validation_passed: bool
    rejection_reason: Optional[str]


@dataclass(frozen=True)
class NestedWalkForwardFoldResult:
    fold_id: str
    candidates: Tuple[CandidateEvaluation, ...]
    selected_variant_id: Optional[str]
    selection_reason: str
    test_report: Optional[object]
    selected_market_config: Optional[Mapping[str, object]]
    selected_regime_thresholds: Optional[Mapping[str, object]]
    selected_backtest_config: Optional[Mapping[str, object]]


def _evaluate_window(
    *,
    symbol: str,
    market_type: str,
    candles_4h: Sequence[Sequence[float]],
    candles_1h: Sequence[Sequence[float]],
    candles_15m: Sequence[Sequence[float]],
    window_start_ms: int,
    window_end_ms: int,
    variant: ParameterSensitivityVariant,
    contract_multiplier: float = 1.0,
    funding_rate_pct_by_15m_timestamp: Optional[Mapping[int, float]] = None,
    cost_per_unit_provider=None,
):
    historical_4h = [row for row in candles_4h if int(row[0]) < window_end_ms]
    historical_1h = [row for row in candles_1h if int(row[0]) < window_end_ms]
    historical_15m = [row for row in candles_15m if int(row[0]) < window_end_ms]
    funding = None
    if funding_rate_pct_by_15m_timestamp is not None:
        funding = {
            timestamp: rate
            for timestamp, rate in funding_rate_pct_by_15m_timestamp.items()
            if timestamp < window_end_ms
        }
    signals, bars = build_raw_candle_replay(
        symbol=symbol,
        market_type=market_type,
        candles_4h=historical_4h,
        candles_1h=historical_1h,
        candles_15m=historical_15m,
        market_config=variant.market_config,
        regime_thresholds=variant.regime_thresholds,
        contract_multiplier=contract_multiplier,
        funding_rate_pct_by_15m_timestamp=funding,
        cost_per_unit_provider=cost_per_unit_provider,
    )
    window_signals = [
        signal for signal in signals
        if window_start_ms
        <= signal.timestamp_ms + TIMEFRAME_MS["15m"]
        < window_end_ms
    ]
    window_bars = [
        bar for bar in bars
        if window_start_ms <= bar.timestamp_ms < window_end_ms
    ]
    return DirectionalBacktester(variant.backtest_config).run(
        window_signals, {symbol: window_bars}
    )


def evaluate_report(report, criteria: OptimizationCriteria) -> Tuple[Optional[float], bool, Optional[str]]:
    """Score one validation report and explain any rejection."""
    trades = int(getattr(report, "total_trades", 0))
    if trades < criteria.min_trades:
        return None, False, f"insufficient_trades:{trades}<{criteria.min_trades}"
    expectancy = float(getattr(report, "expectancy_usdt", 0.0))
    if not math.isfinite(expectancy) or expectancy <= criteria.min_expectancy_usdt:
        return None, False, f"expectancy_not_positive:{expectancy:.6f}"
    profit_factor = float(getattr(report, "profit_factor", 0.0))
    if math.isnan(profit_factor) or profit_factor < criteria.min_profit_factor:
        return None, False, f"profit_factor_below_minimum:{profit_factor:.6f}"
    max_drawdown = float(getattr(report, "max_drawdown_pct", 0.0))
    if max_drawdown > criteria.max_drawdown_pct:
        return None, False, f"max_drawdown_too_high:{max_drawdown:.6f}"
    capped_factor = min(profit_factor, 5.0) if math.isfinite(profit_factor) else 5.0
    score = expectancy * capped_factor - max_drawdown * 0.05
    if not math.isfinite(score):
        return None, False, "score_not_finite"
    return score, True, None


def run_nested_walk_forward(
    *,
    symbol: str,
    market_type: str,
    candles_4h: Sequence[Sequence[float]],
    candles_1h: Sequence[Sequence[float]],
    candles_15m: Sequence[Sequence[float]],
    folds: Sequence[WalkForwardFold],
    variants: Sequence[ParameterSensitivityVariant],
    criteria: Optional[OptimizationCriteria] = None,
    contract_multiplier: float = 1.0,
    funding_rate_pct_by_15m_timestamp: Optional[Mapping[int, float]] = None,
    cost_per_unit_provider=None,
):
    if not folds:
        raise ValueError("at least one walk-forward fold is required")
    ordered = sorted(folds, key=lambda fold: fold.test_start_ms)
    if list(folds) != ordered:
        raise ValueError("walk-forward folds must be supplied in test chronological order")
    for previous, current in zip(ordered, ordered[1:]):
        if current.test_start_ms < previous.test_end_ms:
            raise ValueError("walk-forward test windows must not overlap")
    if not variants:
        raise ValueError("at least one parameter sensitivity variant is required")
    ids = [variant.variant_id for variant in variants]
    if len(set(ids)) != len(ids):
        raise ValueError("parameter sensitivity variant IDs must be unique")
    criteria = criteria or OptimizationCriteria()

    results = []
    for fold in ordered:
        candidates = []
        for variant in variants:
            train_report = _evaluate_window(
                symbol=symbol, market_type=market_type,
                candles_4h=candles_4h, candles_1h=candles_1h,
                candles_15m=candles_15m,
                window_start_ms=fold.train_start_ms,
                window_end_ms=fold.train_end_ms,
                variant=variant,
                contract_multiplier=contract_multiplier,
                funding_rate_pct_by_15m_timestamp=funding_rate_pct_by_15m_timestamp,
                cost_per_unit_provider=cost_per_unit_provider,
            )
            validation_report = _evaluate_window(
                symbol=symbol, market_type=market_type,
                candles_4h=candles_4h, candles_1h=candles_1h,
                candles_15m=candles_15m,
                window_start_ms=fold.validation_start_ms,
                window_end_ms=fold.validation_end_ms,
                variant=variant,
                contract_multiplier=contract_multiplier,
                funding_rate_pct_by_15m_timestamp=funding_rate_pct_by_15m_timestamp,
                cost_per_unit_provider=cost_per_unit_provider,
            )
            score, passed, reason = evaluate_report(validation_report, criteria)
            candidates.append(CandidateEvaluation(
                variant_id=variant.variant_id,
                train_report=train_report,
                validation_report=validation_report,
                validation_score=score,
                validation_passed=passed,
                rejection_reason=reason,
            ))
        passing = [item for item in candidates if item.validation_passed]
        selected = None
        if passing:
            selected = max(
                passing,
                key=lambda item: (item.validation_score, item.variant_id),
            )
            # Deterministic tie-break keeps the lexicographically smaller ID.
            top_score = selected.validation_score
            ties = [
                item for item in passing
                if item.validation_score == top_score
            ]
            selected = min(ties, key=lambda item: item.variant_id)
            selection_reason = "highest_validation_score"
        else:
            selection_reason = "no_variant_passed_validation_criteria"

        test_report = None
        selected_market = None
        selected_regime = None
        selected_backtest = None
        if selected is not None:
            selected_variant = next(
                variant for variant in variants
                if variant.variant_id == selected.variant_id
            )
            test_report = _evaluate_window(
                symbol=symbol, market_type=market_type,
                candles_4h=candles_4h, candles_1h=candles_1h,
                candles_15m=candles_15m,
                window_start_ms=fold.test_start_ms,
                window_end_ms=fold.test_end_ms,
                variant=selected_variant,
                contract_multiplier=contract_multiplier,
                funding_rate_pct_by_15m_timestamp=funding_rate_pct_by_15m_timestamp,
                cost_per_unit_provider=cost_per_unit_provider,
            )
            selected_market = asdict(selected_variant.market_config)
            selected_regime = asdict(selected_variant.regime_thresholds)
            selected_backtest = asdict(selected_variant.backtest_config)
        results.append(NestedWalkForwardFoldResult(
            fold_id=fold.fold_id,
            candidates=tuple(candidates),
            selected_variant_id=(
                selected.variant_id if selected is not None else None
            ),
            selection_reason=selection_reason,
            test_report=test_report,
            selected_market_config=selected_market,
            selected_regime_thresholds=selected_regime,
            selected_backtest_config=selected_backtest,
        ))
    return tuple(results)


def cartesian_variants(
    *,
    base_market: DirectionalMarketDataConfig,
    base_regime: RegimeThresholds,
    base_backtest: BacktestConfig,
    overrides: Mapping[str, Sequence[object]],
) -> Tuple[ParameterSensitivityVariant, ...]:
    """Build a named grid of variants from dot-path override lists.

    Supported key prefixes are ``market.*``, ``regime.*`` and ``backtest.*``.
    """
    if not overrides:
        raise ValueError("at least one override axis is required")
    axes = []
    for path, values in sorted(overrides.items()):
        if not values:
            raise ValueError(f"override axis {path} has no values")
        axes.append((path, tuple(values)))
    combos = [()]
    for path, values in axes:
        combos = [combo + ((path, value),) for combo in combos for value in values]

    variants = []
    for combo in combos:
        market_changes = {}
        regime_changes = {}
        backtest_changes = {}
        labels = []
        for path, value in combo:
            prefix, _, field = path.partition(".")
            if not field:
                raise ValueError(f"override path must be prefixed: {path}")
            target = {
                "market": market_changes,
                "regime": regime_changes,
                "backtest": backtest_changes,
            }.get(prefix)
            if target is None:
                raise ValueError(f"unsupported override prefix: {prefix}")
            target[field] = value
            labels.append(f"{prefix}.{field}={value}")
        variants.append(ParameterSensitivityVariant(
            variant_id="|".join(labels),
            market_config=replace(base_market, **market_changes),
            regime_thresholds=replace(base_regime, **regime_changes),
            backtest_config=replace(base_backtest, **backtest_changes),
        ))
    return tuple(variants)
