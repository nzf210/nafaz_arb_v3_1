"""Deterministic 4H regime classification for Directional Trading v1."""

from dataclasses import dataclass
from enum import Enum
import math
from typing import Optional


class MarketRegime(str, Enum):
    BULLISH_STRONG = "BULLISH_STRONG"
    BULLISH_WEAK = "BULLISH_WEAK"
    BEARISH_STRONG = "BEARISH_STRONG"
    BEARISH_WEAK = "BEARISH_WEAK"
    SIDEWAYS = "SIDEWAYS"
    EXTREME_VOLATILITY = "EXTREME_VOLATILITY"
    UNCERTAIN = "UNCERTAIN"


class DirectionalAction(str, Enum):
    SPOT_LONG = "SPOT_LONG"
    FUTURES_SHORT = "FUTURES_SHORT"
    NO_ENTRY = "NO_ENTRY"


@dataclass(frozen=True)
class RegimeMetrics:
    close: float
    ema_fast: float
    ema_slow: float
    adx: float
    atr_pct: float
    ema_slow_slope_pct: float


@dataclass(frozen=True)
class RegimeThresholds:
    adx_sideways_max: float
    adx_weak_min: float
    adx_strong_min: float
    atr_pct_extreme_min: float
    # Price this many 4H ATRs beyond the slow EMA is already a stretched
    # move, not a fresh trend: it is the signature of entering a bounce off a
    # crashed daily chart or shorting a washed-out low. 0 disables the guard.
    max_extension_atr: float = 0.0

    def __post_init__(self):
        values = (
            self.adx_sideways_max,
            self.adx_weak_min,
            self.adx_strong_min,
            self.atr_pct_extreme_min,
            self.max_extension_atr,
        )
        if not all(math.isfinite(v) and v >= 0 for v in values):
            raise ValueError("regime thresholds must be finite and non-negative")
        if not self.adx_sideways_max < self.adx_weak_min <= self.adx_strong_min:
            raise ValueError("ADX thresholds must satisfy sideways < weak <= strong")
        if self.atr_pct_extreme_min <= 0:
            raise ValueError("extreme ATR percentage threshold must be > 0")


def is_overextended(
    metrics: RegimeMetrics, action: DirectionalAction, max_extension_atr: float
) -> bool:
    """True when price is too far from the slow EMA for a new entry.

    Distance is measured in 4H ATRs (``atr_pct`` is ATR as a percent of close),
    so the limit is volatility-relative and comparable across coins. A LONG is
    stretched when price sits far *above* the EMA, a SHORT when far *below*.
    """
    if max_extension_atr <= 0 or action == DirectionalAction.NO_ENTRY:
        return False
    values = (metrics.close, metrics.ema_slow, metrics.atr_pct)
    if not all(math.isfinite(v) and v > 0 for v in values):
        return True
    atr = metrics.close * metrics.atr_pct / 100.0
    if atr <= 0:
        return True
    distance_atr = (metrics.close - metrics.ema_slow) / atr
    if action == DirectionalAction.SPOT_LONG:
        return distance_atr > max_extension_atr
    return -distance_atr > max_extension_atr


def classify_market_regime(metrics: RegimeMetrics, thresholds: RegimeThresholds) -> MarketRegime:
    values = (
        metrics.close,
        metrics.ema_fast,
        metrics.ema_slow,
        metrics.adx,
        metrics.atr_pct,
        metrics.ema_slow_slope_pct,
    )
    if not all(math.isfinite(v) for v in values):
        return MarketRegime.UNCERTAIN
    if min(metrics.close, metrics.ema_fast, metrics.ema_slow) <= 0 or metrics.adx < 0 or metrics.atr_pct < 0:
        return MarketRegime.UNCERTAIN
    if metrics.atr_pct >= thresholds.atr_pct_extreme_min:
        return MarketRegime.EXTREME_VOLATILITY

    bullish = (
        metrics.close > metrics.ema_fast > metrics.ema_slow
        and metrics.ema_slow_slope_pct > 0
    )
    bearish = (
        metrics.close < metrics.ema_fast < metrics.ema_slow
        and metrics.ema_slow_slope_pct < 0
    )
    if bullish:
        if metrics.adx >= thresholds.adx_strong_min:
            return MarketRegime.BULLISH_STRONG
        if metrics.adx >= thresholds.adx_weak_min:
            return MarketRegime.BULLISH_WEAK
    if bearish:
        if metrics.adx >= thresholds.adx_strong_min:
            return MarketRegime.BEARISH_STRONG
        if metrics.adx >= thresholds.adx_weak_min:
            return MarketRegime.BEARISH_WEAK
    if metrics.adx <= thresholds.adx_sideways_max:
        return MarketRegime.SIDEWAYS
    return MarketRegime.UNCERTAIN


def action_for_regime(regime: MarketRegime) -> DirectionalAction:
    if regime in (MarketRegime.BULLISH_STRONG, MarketRegime.BULLISH_WEAK):
        return DirectionalAction.SPOT_LONG
    if regime in (MarketRegime.BEARISH_STRONG, MarketRegime.BEARISH_WEAK):
        return DirectionalAction.FUTURES_SHORT
    return DirectionalAction.NO_ENTRY


def resolve_entry_action(
    regime: MarketRegime,
    metrics: RegimeMetrics,
    allow_bias_without_alignment: bool = False,
    max_extension_atr: float = 0.0,
) -> DirectionalAction:
    """Return the entry side, optionally falling back to the 4H EMA bias.

    The Go market screen only requires EMA fast/slow bias, so a stricter
    Python classification of SIDEWAYS/UNCERTAIN used to veto candidates the
    live scanner had already published. When explicitly enabled, the same EMA
    bias decides the side instead of blocking. EXTREME_VOLATILITY always
    blocks because it is a risk guard, not a direction call.

    ``max_extension_atr`` > 0 additionally refuses an entry when price is
    already that many 4H ATRs beyond the slow EMA: the signature of a crash
    or blow-off move that the 4H EMA/ADX regime alone cannot see.
    """
    action = action_for_regime(regime)
    if action == DirectionalAction.NO_ENTRY:
        action = _bias_fallback_action(regime, metrics, allow_bias_without_alignment)
    if action == DirectionalAction.NO_ENTRY:
        return action
    if is_overextended(metrics, action, max_extension_atr):
        return DirectionalAction.NO_ENTRY
    return action


def _bias_fallback_action(
    regime: MarketRegime,
    metrics: RegimeMetrics,
    allow_bias_without_alignment: bool,
) -> DirectionalAction:
    """EMA-bias side when the strict 4H classification is non-directional."""
    if not allow_bias_without_alignment:
        return DirectionalAction.NO_ENTRY
    if regime not in (MarketRegime.SIDEWAYS, MarketRegime.UNCERTAIN):
        return DirectionalAction.NO_ENTRY
    values = (metrics.ema_fast, metrics.ema_slow)
    if not all(math.isfinite(value) and value > 0 for value in values):
        return DirectionalAction.NO_ENTRY
    if metrics.ema_fast > metrics.ema_slow:
        return DirectionalAction.SPOT_LONG
    if metrics.ema_fast < metrics.ema_slow:
        return action_for_regime(MarketRegime.BEARISH_WEAK)
    return DirectionalAction.NO_ENTRY
