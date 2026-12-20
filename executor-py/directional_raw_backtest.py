"""Raw OHLCV to production-evaluator historical replay for Directional v1.

All timestamps are candle-open UTC milliseconds. A decision is made only after
its 15m candle closes; higher-timeframe inputs are filtered by close time.
"""
import math
from typing import Mapping, Optional, Sequence

from directional_backtest import BacktestBar, BacktestSignal
from directional_engine import evaluate_directional_signal
from directional_indicators import (
    atr_series, build_regime_metrics, build_structure_candles,
    confirmed_swing_levels, volume_ratio,
)
from directional_market_data import DirectionalMarketDataConfig
from directional_regime import (
    DirectionalAction, RegimeThresholds,
    action_for_regime, classify_market_regime,
)

TIMEFRAME_MS = {"4h": 14_400_000, "1h": 3_600_000, "15m": 900_000}


def _validate_ohlcv(rows: Sequence[Sequence[float]], timeframe: str):
    if timeframe not in TIMEFRAME_MS:
        raise ValueError(f"unsupported timeframe: {timeframe}")
    if not rows:
        raise ValueError(f"{timeframe} OHLCV is empty")
    result = []
    interval = TIMEFRAME_MS[timeframe]
    for row in rows:
        if len(row) < 6:
            raise ValueError(f"{timeframe} OHLCV row must contain timestamp and OHLCV")
        timestamp, open_, high, low, close, volume = (float(value) for value in row[:6])
        if (
            not all(math.isfinite(value) for value in
                    (timestamp, open_, high, low, close, volume))
            or timestamp <= 0 or int(timestamp) != timestamp
            or int(timestamp) % interval != 0
            or min(open_, high, low, close) <= 0 or volume < 0
            or high < max(open_, close, low) or low > min(open_, close, high)
        ):
            raise ValueError(f"invalid {timeframe} OHLCV row")
        normalized = (int(timestamp), open_, high, low, close, volume)
        if result and normalized[0] <= result[-1][0]:
            raise ValueError(f"{timeframe} OHLCV timestamps must be strictly increasing")
        result.append(normalized)
    return result


def build_raw_candle_replay(
    symbol: str,
    market_type: str,
    candles_4h: Sequence[Sequence[float]],
    candles_1h: Sequence[Sequence[float]],
    candles_15m: Sequence[Sequence[float]],
    market_config: DirectionalMarketDataConfig,
    regime_thresholds: RegimeThresholds,
    *,
    contract_multiplier: float = 1.0,
    funding_rate_pct_by_15m_timestamp: Optional[Mapping[int, float]] = None,
    cost_per_unit_provider=None,
):
    """Return (BacktestSignal list, BacktestBar list) using the live signal evaluator.

    For linear perpetual replay the caller must supply an explicit funding map,
    keyed by 15m candle-open timestamp. Missing keys mean no funding event in
    that bar; they are not an inferred funding-rate estimate.
    """
    if not str(symbol).strip():
        raise ValueError("symbol is required")
    if market_type not in ("spot", "linear_perpetual"):
        raise ValueError("market_type must be spot or linear_perpetual")
    if not math.isfinite(contract_multiplier) or contract_multiplier <= 0:
        raise ValueError("contract_multiplier must be finite and > 0")
    if market_type == "linear_perpetual" and funding_rate_pct_by_15m_timestamp is None:
        raise ValueError("explicit historical funding map is required for Futures replay")

    series = {
        "4h": _validate_ohlcv(candles_4h, "4h"),
        "1h": _validate_ohlcv(candles_1h, "1h"),
        "15m": _validate_ohlcv(candles_15m, "15m"),
    }
    funding = dict(funding_rate_pct_by_15m_timestamp or {})
    for timestamp, rate in funding.items():
        if not isinstance(timestamp, int) or not math.isfinite(float(rate)):
            raise ValueError("funding map must contain integer timestamps and finite rates")

    signals = []
    bars = []
    cfg = market_config
    for candle_15m in series["15m"]:
        decision_ms = candle_15m[0] + TIMEFRAME_MS["15m"]
        # Only candles whose entire interval has ended by the decision time.
        closed = {
            tf: [row for row in series[tf] if row[0] + TIMEFRAME_MS[tf] <= decision_ms]
            for tf in ("4h", "1h", "15m")
        }
        c4 = closed["4h"][-cfg.candle_limit_4h:]
        c1 = closed["1h"][-cfg.candle_limit_1h:]
        c15 = closed["15m"][-cfg.candle_limit_15m:]
        if not c4 or not c1 or not c15:
            continue
        try:
            metrics_4h = build_regime_metrics(
                c4, cfg.ema_fast_period, cfg.ema_slow_period, cfg.adx_period,
                cfg.atr_period, cfg.slope_lookback,
            )
            regime = classify_market_regime(metrics_4h, regime_thresholds)
            atr_values = atr_series(
                [row[2] for row in c1], [row[3] for row in c1],
                [row[4] for row in c1], cfg.atr_period,
            )
            atr_1h = atr_values[-1]
            if atr_1h is None:
                continue
            structure_1h = build_structure_candles(c1)
            highs_1h, lows_1h = confirmed_swing_levels(
                structure_1h, cfg.swing_left_bars, cfg.swing_right_bars,
            )
            structure_15m = build_structure_candles(c15)
            highs_15m, lows_15m = confirmed_swing_levels(
                structure_15m, cfg.swing_left_bars, cfg.swing_right_bars,
            )
            action = action_for_regime(regime)
            trigger = (
                highs_15m[-1] if highs_15m else None
            ) if action == DirectionalAction.SPOT_LONG else (
                lows_15m[-1] if lows_15m else None
            )
            funding_rate = float(funding.get(int(candle_15m[0]), 0.0))
            bars.append(BacktestBar(
                timestamp_ms=int(candle_15m[0]),
                open=candle_15m[1], high=candle_15m[2], low=candle_15m[3],
                close=candle_15m[4], atr_1h=float(atr_1h),
                swing_low_1h=lows_1h[-1] if lows_1h else None,
                swing_high_1h=highs_1h[-1] if highs_1h else None,
                regime=regime, funding_rate_pct=funding_rate,
            ))
            if action == DirectionalAction.NO_ENTRY or trigger is None:
                continue
            close_15m = c15[-1][4]
            targets = (
                [level for level in highs_1h if level > close_15m]
                if action == DirectionalAction.SPOT_LONG
                else [level for level in lows_1h if level < close_15m]
            )
            evaluation = evaluate_directional_signal(
                regime_metrics_4h=metrics_4h,
                regime_thresholds=regime_thresholds,
                candles_1h=structure_1h,
                close_15m=close_15m,
                trigger_level_15m=trigger,
                volume_ratio_15m=volume_ratio(c15, cfg.volume_lookback),
                minimum_volume_ratio_15m=cfg.minimum_volume_ratio_15m,
                atr_1h=float(atr_1h),
                stop_buffer_atr=cfg.stop_buffer_atr,
                structural_targets_1h=targets,
                cost_per_unit_usdt=(
                    cost_per_unit_provider(symbol, close_15m)
                    if cost_per_unit_provider is not None
                    else cfg.cost_per_unit_usdt
                ),
                minimum_net_reward_risk=cfg.minimum_net_reward_risk,
                signal_timestamp_ms=int(c15[-1][0]),
                structure_break_tolerance_pct=getattr(cfg, "structure_break_tolerance_pct", 0.0),
                allow_bias_without_alignment=getattr(cfg, "allow_bias_without_alignment", False),
                stop_min_regime_atr=getattr(cfg, "stop_min_regime_atr", 0.0),
            )
            draft = evaluation.signal
            if draft is None:
                continue
            side = "LONG" if draft.action == DirectionalAction.SPOT_LONG else "SHORT"
            signals.append(BacktestSignal(
                timestamp_ms=int(c15[-1][0]), symbol=symbol, side=side,
                market_type=market_type, entry_reference=draft.entry_price,
                initial_stop=draft.initial_stop, tp1_price=draft.targets.tp1,
                tp2_price=draft.targets.tp2,
                contract_multiplier=float(contract_multiplier),
            ))
        except (ValueError, TypeError, IndexError):
            # Incomplete indicator warm-up or an invalid decision window fails closed.
            continue

    return signals, bars
