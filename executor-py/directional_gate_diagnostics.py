"""Pure gate-level evaluation for the Directional v1 signal pipeline.

Kept separate from the Redis/CLI layer so the gate math stays under the
SonarQube 500-line limit and can be tested without a Redis connection. This
module performs no I/O.
"""

import math
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Sequence

from directional_engine import evaluate_directional_signal
from directional_indicators import (
    atr_series,
    build_regime_metrics,
    build_structure_candles,
    confirmed_swing_levels,
    volume_ratio,
)
from directional_regime import (
    DirectionalAction,
    RegimeThresholds,
    classify_market_regime,
    resolve_entry_action,
)
from directional_stops import calculate_initial_stop
from directional_structure import find_confirmed_swings
from directional_targets import select_structure_targets


@dataclass(frozen=True)
class DiagnosticSettings:
    """Signal thresholds copied from the live Directional configuration."""

    regime: RegimeThresholds
    ema_fast_period: int
    ema_slow_period: int
    adx_period: int
    atr_period: int
    slope_lookback: int
    volume_lookback: int
    minimum_volume_ratio_15m: float
    stop_buffer_atr: float
    minimum_net_reward_risk: float
    swing_left_bars: int
    swing_right_bars: int
    candle_limit_4h: int
    candle_limit_1h: int
    candle_limit_15m: int
    max_candle_staleness_intervals: float
    max_ticker_staleness_ms: int
    execution_max_slippage_pct: float
    funding_buffer_pct: float
    structure_break_tolerance_pct: float = 0.0
    allow_bias_without_alignment: bool = False
    candle_limit_1d: int = 0
    daily_ema_period: int = 0
    stop_min_regime_atr: float = 0.0

    @classmethod
    def from_config(cls, config: Mapping[str, Any]) -> "DiagnosticSettings":
        indicators = config["indicators"]
        regime = config["regime"]
        execution = config["execution_5m"]
        return cls(
            regime=RegimeThresholds(
                adx_sideways_max=float(regime["adx_sideways_max"]),
                adx_weak_min=float(regime["adx_weak_min"]),
                adx_strong_min=float(regime["adx_strong_min"]),
                atr_pct_extreme_min=float(regime["atr_pct_extreme_min"]),
                max_extension_atr=float(regime.get("max_extension_atr", 0.0)),
            ),
            ema_fast_period=int(indicators["ema_fast_period"]),
            ema_slow_period=int(indicators["ema_slow_period"]),
            adx_period=int(indicators["adx_period"]),
            atr_period=int(indicators["atr_period"]),
            slope_lookback=int(indicators["slope_lookback"]),
            volume_lookback=int(indicators["volume_lookback"]),
            minimum_volume_ratio_15m=float(config["entry"]["minimum_volume_ratio_15m"]),
            stop_buffer_atr=float(config["stop"]["buffer_atr"]),
            stop_min_regime_atr=float(config["stop"].get("min_regime_atr", 0.0)),
            minimum_net_reward_risk=float(config["take_profit"]["minimum_net_reward_risk"]),
            structure_break_tolerance_pct=float(
                config["entry"].get("structure_break_tolerance_pct", 0.0)
            ),
            allow_bias_without_alignment=bool(
                regime.get("allow_bias_without_alignment", False)
            ),
            swing_left_bars=int(indicators["swing_left_bars"]),
            swing_right_bars=int(indicators["swing_right_bars"]),
            candle_limit_4h=int(indicators["candle_limit_4h"]),
            candle_limit_1h=int(indicators["candle_limit_1h"]),
            candle_limit_15m=int(indicators["candle_limit_15m"]),
            candle_limit_1d=int(indicators.get("candle_limit_1d", 0)),
            daily_ema_period=int(regime.get("daily_ema_period", 0)),
            max_candle_staleness_intervals=float(
                indicators["max_candle_staleness_intervals"]
            ),
            max_ticker_staleness_ms=int(indicators["max_ticker_staleness_ms"]),
            execution_max_slippage_pct=float(execution["max_slippage_pct"]),
            funding_buffer_pct=float(execution["funding_buffer_pct"]),
        )


def estimated_cost_per_unit(
    settings: DiagnosticSettings, market_type: str, entry_price: float, taker_fee: float
) -> float:
    """Approximate the per-base-unit cost the live constraints provider charges.

    ``CCXTMarketConstraintsProvider`` charges ``2 * taker + 2 * max_slippage_pct
    / 100 + funding_buffer_pct / 100`` of notional, expressed per base unit.
    """
    if not math.isfinite(entry_price) or entry_price <= 0:
        raise ValueError("entry price must be finite and > 0")
    round_trip = 2.0 * float(taker_fee) + 2.0 * settings.execution_max_slippage_pct / 100.0
    if str(market_type) == "linear_perpetual":
        round_trip += settings.funding_buffer_pct / 100.0
    return entry_price * round_trip


def _engine_verdict(
    settings: DiagnosticSettings,
    metrics_4h: Any,
    candles_1h: Sequence[Any],
    close_15m: float,
    trigger: float,
    volume: float,
    atr_1h: float,
    targets: Sequence[float],
    cost_per_unit: float,
    signal_timestamp_ms: Optional[int],
) -> str:
    try:
        evaluation = evaluate_directional_signal(
            regime_metrics_4h=metrics_4h,
            regime_thresholds=settings.regime,
            candles_1h=candles_1h,
            close_15m=close_15m,
            trigger_level_15m=trigger,
            volume_ratio_15m=volume,
            minimum_volume_ratio_15m=settings.minimum_volume_ratio_15m,
            atr_1h=atr_1h,
            stop_buffer_atr=settings.stop_buffer_atr,
            stop_min_regime_atr=settings.stop_min_regime_atr,
            structural_targets_1h=targets,
            cost_per_unit_usdt=cost_per_unit,
            minimum_net_reward_risk=settings.minimum_net_reward_risk,
            signal_timestamp_ms=signal_timestamp_ms,
            structure_break_tolerance_pct=settings.structure_break_tolerance_pct,
            allow_bias_without_alignment=settings.allow_bias_without_alignment,
        )
    except (TypeError, ValueError) as exc:
        return "diagnostic_error:%s" % exc
    return evaluation.reason


def diagnose_candles(
    settings: DiagnosticSettings,
    exchange: str,
    symbol: str,
    market_type: str,
    candles_4h: Sequence[Sequence[float]],
    candles_1h: Sequence[Sequence[float]],
    candles_15m: Sequence[Sequence[float]],
    cost_per_unit_usdt: float = 0.0,
    signal_timestamp_ms: Optional[int] = None,
) -> Dict[str, Any]:
    """Explain every gate for one market from already-normalized candles."""
    metrics_4h = build_regime_metrics(
        candles_4h,
        settings.ema_fast_period,
        settings.ema_slow_period,
        settings.adx_period,
        settings.atr_period,
        settings.slope_lookback,
    )
    regime = classify_market_regime(metrics_4h, settings.regime)
    action = resolve_entry_action(
        regime, metrics_4h, settings.allow_bias_without_alignment,
        settings.regime.max_extension_atr,
    )

    structure_1h = build_structure_candles(candles_1h)
    highs_1h, lows_1h = confirmed_swing_levels(
        structure_1h, settings.swing_left_bars, settings.swing_right_bars
    )
    atr_values = atr_series(
        [c[2] for c in candles_1h],
        [c[3] for c in candles_1h],
        [c[4] for c in candles_1h],
        settings.atr_period,
    )
    atr_1h = atr_values[-1]

    structure_15m = build_structure_candles(candles_15m)
    highs_15m, lows_15m = confirmed_swing_levels(
        structure_15m, settings.swing_left_bars, settings.swing_right_bars
    )
    close_15m = float(candles_15m[-1][4])
    if action == DirectionalAction.SPOT_LONG:
        trigger = highs_15m[-1] if highs_15m else None
        targets = [level for level in highs_1h if level > close_15m]
        side = "LONG"
    else:
        trigger = lows_15m[-1] if lows_15m else None
        targets = [level for level in lows_1h if level < close_15m]
        side = "SHORT"
    volume = volume_ratio(candles_15m, settings.volume_lookback)

    stop: Optional[float] = None
    plan = None
    structure_error = None
    if atr_1h is not None and trigger is not None and action != DirectionalAction.NO_ENTRY:
        try:
            structure = find_confirmed_swings(
                structure_1h,
                settings.swing_left_bars,
                settings.swing_right_bars,
                reference_price=close_15m,
            )
            stop = calculate_initial_stop(
                side, close_15m, structure.swing_low, structure.swing_high,
                float(atr_1h), settings.stop_buffer_atr,
                metrics_4h.close * metrics_4h.atr_pct / 100.0
                * settings.stop_min_regime_atr,
            )
            plan = select_structure_targets(
                side, close_15m, stop, targets,
                cost_per_unit_usdt, settings.minimum_net_reward_risk,
            )
        except (TypeError, ValueError) as exc:
            structure_error = str(exc)

    if atr_1h is None:
        engine_verdict = "1h_atr_warmup_incomplete"
    elif trigger is None:
        engine_verdict = "15m_structure_trigger_unavailable"
    else:
        engine_verdict = _engine_verdict(
            settings, metrics_4h, structure_1h, close_15m, float(trigger),
            volume, float(atr_1h), targets, cost_per_unit_usdt,
            signal_timestamp_ms,
        )

    risk_pct = None
    if stop is not None and close_15m > 0:
        risk_pct = abs(close_15m - stop) / close_15m * 100.0
    break_pct = None
    if trigger:
        break_pct = (close_15m / float(trigger) - 1.0) * 100.0

    return {
        "exchange": exchange,
        "symbol": symbol,
        "market_type": market_type,
        "action": action.value,
        "regime": regime.value,
        "adx": round(float(metrics_4h.adx), 2),
        "atr_pct": round(float(metrics_4h.atr_pct), 3),
        "slope_pct": round(float(metrics_4h.ema_slow_slope_pct), 4),
        "close": close_15m,
        "ema_fast": round(float(metrics_4h.ema_fast), 6),
        "ema_slow": round(float(metrics_4h.ema_slow), 6),
        "trigger": trigger,
        "break_pct": None if break_pct is None else round(break_pct, 4),
        "volume_ratio": round(float(volume), 4),
        "atr_1h": None if atr_1h is None else round(float(atr_1h), 6),
        "stop": stop,
        "risk_pct": None if risk_pct is None else round(risk_pct, 4),
        "tp1": None if plan is None else plan.tp1,
        "tp1_net_rr": None if plan is None else round(float(plan.tp1_net_rr), 4),
        "required_rr": settings.minimum_net_reward_risk,
        "cost_per_unit_usdt": round(float(cost_per_unit_usdt), 8),
        "structure_error": structure_error,
        "engine_verdict": engine_verdict,
    }
