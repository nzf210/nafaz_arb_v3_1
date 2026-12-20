"""Deterministic multi-timeframe Directional Trading v1 signal assembly."""

from dataclasses import dataclass
import math
from typing import Optional, Sequence

from directional_entry import confirm_15m_entry
from directional_regime import (
    DirectionalAction, MarketRegime, RegimeMetrics, RegimeThresholds,
    action_for_regime, classify_market_regime, resolve_entry_action,
)
from directional_stops import calculate_initial_stop
from directional_structure import Candle, find_confirmed_swings
from directional_targets import TargetPlan, select_structure_targets


@dataclass(frozen=True)
class DirectionalSignalDraft:
    action: DirectionalAction
    regime: MarketRegime
    entry_price: float
    initial_stop: float
    targets: TargetPlan
    atr_1h_snapshot: float
    swing_high_1h: Optional[float]
    swing_low_1h: Optional[float]
    signal_timestamp_ms: Optional[int] = None


@dataclass(frozen=True)
class SignalEvaluation:
    signal: Optional[DirectionalSignalDraft]
    reason: str


def evaluate_directional_signal(
    regime_metrics_4h: RegimeMetrics,
    regime_thresholds: RegimeThresholds,
    candles_1h: Sequence[Candle],
    close_15m: float,
    trigger_level_15m: float,
    volume_ratio_15m: float,
    minimum_volume_ratio_15m: float,
    atr_1h: float,
    stop_buffer_atr: float,
    structural_targets_1h: Sequence[float],
    cost_per_unit_usdt: float,
    minimum_net_reward_risk: float,
    signal_timestamp_ms: Optional[int] = None,
    structure_break_tolerance_pct: float = 0.0,
    allow_bias_without_alignment: bool = False,
    stop_min_regime_atr: float = 0.0,
) -> SignalEvaluation:
    regime = classify_market_regime(regime_metrics_4h, regime_thresholds)
    max_extension_atr = regime_thresholds.max_extension_atr
    action = resolve_entry_action(
        regime, regime_metrics_4h, allow_bias_without_alignment, max_extension_atr
    )
    if action == DirectionalAction.NO_ENTRY:
        # Distinguish the extension veto from the regime's own block so the
        # telegram verdict and counters explain the real reason.
        if resolve_entry_action(
            regime, regime_metrics_4h, allow_bias_without_alignment, 0.0
        ) != DirectionalAction.NO_ENTRY:
            return SignalEvaluation(None, "regime_blocks_entry:overextended")
        return SignalEvaluation(None, f"regime_blocks_entry:{regime.value}")

    # confirm_15m_entry derives the side from the regime label, so a bias
    # fallback maps the non-directional label onto the matching weak regime.
    entry_regime = regime
    if action_for_regime(regime) != action:
        entry_regime = (
            MarketRegime.BULLISH_WEAK
            if action == DirectionalAction.SPOT_LONG
            else MarketRegime.BEARISH_WEAK
        )

    entry = confirm_15m_entry(
        entry_regime, close_15m, trigger_level_15m,
        volume_ratio_15m, minimum_volume_ratio_15m,
        structure_break_tolerance_pct,
    )
    if not entry.confirmed:
        return SignalEvaluation(None, f"entry_not_confirmed:{entry.reason}")

    try:
        # Anchor swings to the actual entry price. The newest swing may sit on
        # the wrong side of price (a wick low above entry in an uptrend), which
        # made calculate_initial_stop reject most otherwise valid signals.
        structure = find_confirmed_swings(candles_1h, reference_price=close_15m)
        side = "LONG" if entry.action == DirectionalAction.SPOT_LONG else "SHORT"
        stop_min_distance = 0.0
        if stop_min_regime_atr > 0:
            atr_4h = regime_metrics_4h.close * regime_metrics_4h.atr_pct / 100.0
            if not (math.isfinite(atr_4h) and atr_4h > 0):
                return SignalEvaluation(None, "regime_atr_unavailable_for_stop_floor")
            stop_min_distance = atr_4h * stop_min_regime_atr
        stop = calculate_initial_stop(
            side, close_15m, structure.swing_low, structure.swing_high,
            atr_1h, stop_buffer_atr, stop_min_distance,
        )
        targets = select_structure_targets(
            side, close_15m, stop, structural_targets_1h,
            cost_per_unit_usdt, minimum_net_reward_risk,
        )
    except (TypeError, ValueError) as exc:
        return SignalEvaluation(None, f"structure_or_risk_invalid:{exc}")

    if targets is None:
        return SignalEvaluation(None, "no_structure_target_meets_net_reward_risk")

    return SignalEvaluation(
        DirectionalSignalDraft(
            action=entry.action,
            regime=regime,
            entry_price=close_15m,
            initial_stop=stop,
            targets=targets,
            atr_1h_snapshot=atr_1h,
            swing_high_1h=structure.swing_high,
            swing_low_1h=structure.swing_low,
            signal_timestamp_ms=signal_timestamp_ms,
        ),
        "signal_validated",
    )
