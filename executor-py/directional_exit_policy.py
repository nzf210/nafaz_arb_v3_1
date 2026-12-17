"""Deterministic TP/SL/thesis/trailing exit decisions for directional positions."""

from dataclasses import dataclass
from enum import Enum
import math
from typing import Optional

from directional_regime import MarketRegime
from directional_stops import tighten_trailing_stop


class ExitAction(str, Enum):
    NONE = "NONE"
    PARTIAL_TP1 = "PARTIAL_TP1"
    ACTIVATE_TRAILING = "ACTIVATE_TRAILING"
    CLOSE_TP2 = "CLOSE_TP2"
    CLOSE_STOP = "CLOSE_STOP"
    CLOSE_THESIS_INVALID = "CLOSE_THESIS_INVALID"
    UPDATE_TRAILING_STOP = "UPDATE_TRAILING_STOP"
    MANUAL_CLOSE = "MANUAL_CLOSE"


@dataclass(frozen=True)
class ExitDecision:
    action: ExitAction
    quantity: float = 0.0
    new_stop: Optional[float] = None
    reason: str = ""


def evaluate_directional_exit(
    side: str,
    current_price: float,
    quantity: float,
    current_stop: float,
    tp1_price: float,
    tp2_price: Optional[float],
    tp1_hit: bool,
    trailing_active: bool,
    regime: MarketRegime,
    atr_1h: float,
    swing_low_1h: Optional[float],
    swing_high_1h: Optional[float],
    stop_buffer_atr: float,
    quantity_step: float,
    minimum_quantity: float,
    tp1_fraction: Optional[float] = None,
) -> ExitDecision:
    direction = side.strip().upper()
    if direction not in ("LONG", "SHORT"):
        raise ValueError("side must be LONG or SHORT")
    numeric = (current_price, quantity, current_stop, tp1_price, atr_1h,
               stop_buffer_atr, quantity_step, minimum_quantity)
    if not all(math.isfinite(v) for v in numeric):
        raise ValueError("exit policy inputs must be finite")
    if min(current_price, quantity, current_stop, tp1_price, atr_1h,
            stop_buffer_atr, quantity_step, minimum_quantity) <= 0:
        raise ValueError("exit policy prices, quantity, ATR and steps must be > 0")
    if tp2_price is not None and (not math.isfinite(tp2_price) or tp2_price <= 0):
        raise ValueError("TP2 price must be finite and > 0")
    if tp1_fraction is not None and (
        not math.isfinite(tp1_fraction) or not 0 < tp1_fraction < 1
    ):
        raise ValueError("TP1 fraction must be in (0, 1)")
    if direction == "LONG":
        stop_hit = current_price <= current_stop
        tp1_hit_now = current_price >= tp1_price
        tp2_hit_now = tp2_price is not None and current_price >= tp2_price
        # Only a confirmed opposite trend (or extreme volatility) invalidates
        # the thesis. SIDEWAYS/UNCERTAIN are normal pullback noise; exiting on
        # them cut healthy trades minutes after entry (live 2026-12-15) before
        # the stop or TP could decide.
        invalid_regime = regime in (
            MarketRegime.BEARISH_STRONG, MarketRegime.BEARISH_WEAK,
            MarketRegime.EXTREME_VOLATILITY,
        )
    else:
        stop_hit = current_price >= current_stop
        tp1_hit_now = current_price <= tp1_price
        tp2_hit_now = tp2_price is not None and current_price <= tp2_price
        invalid_regime = regime in (
            MarketRegime.BULLISH_STRONG, MarketRegime.BULLISH_WEAK,
            MarketRegime.EXTREME_VOLATILITY,
        )

    if stop_hit:
        return ExitDecision(ExitAction.CLOSE_STOP, quantity, reason="exchange_stop_level_reached")
    if invalid_regime:
        return ExitDecision(ExitAction.CLOSE_THESIS_INVALID, quantity, reason="4h_regime_invalidated")
    if tp2_hit_now:
        return ExitDecision(ExitAction.CLOSE_TP2, quantity, reason="tp2_structure_target_reached")
    if tp1_hit_now and not tp1_hit:
        if tp1_fraction is None:
            return ExitDecision(
                ExitAction.ACTIVATE_TRAILING, 0.0,
                reason="tp1_reached_partial_not_configured_trailing_only",
            )
        partial = math.floor((quantity * tp1_fraction) / quantity_step + 1e-12) * quantity_step
        remaining = quantity - partial
        if partial < minimum_quantity or remaining < minimum_quantity:
            return ExitDecision(
                ExitAction.ACTIVATE_TRAILING, 0.0,
                reason="tp1_partial_below_exchange_minimum_trailing_only",
            )
        return ExitDecision(
            ExitAction.PARTIAL_TP1, partial,
            reason="tp1_structure_target_reached",
        )

    if tp1_hit or trailing_active:
        if direction == "LONG":
            if swing_low_1h is None or not math.isfinite(swing_low_1h) or swing_low_1h <= 0:
                return ExitDecision(ExitAction.NONE, reason="trailing_swing_low_unavailable")
            proposed = swing_low_1h - atr_1h * stop_buffer_atr
            if proposed >= current_price:
                return ExitDecision(ExitAction.CLOSE_STOP, quantity, reason="trailing_stop_crossed_price")
        else:
            if swing_high_1h is None or not math.isfinite(swing_high_1h) or swing_high_1h <= 0:
                return ExitDecision(ExitAction.NONE, reason="trailing_swing_high_unavailable")
            proposed = swing_high_1h + atr_1h * stop_buffer_atr
            if proposed <= current_price:
                return ExitDecision(ExitAction.CLOSE_STOP, quantity, reason="trailing_stop_crossed_price")
        tightened = tighten_trailing_stop(direction, current_stop, proposed)
        epsilon = max(1e-12, abs(current_stop) * 1e-9)
        if (
            (direction == "LONG" and tightened > current_stop + epsilon)
            or (direction == "SHORT" and tightened < current_stop - epsilon)
        ):
            return ExitDecision(
                ExitAction.UPDATE_TRAILING_STOP, 0.0, tightened,
                "monotonic_trailing_stop_tightened",
            )
    return ExitDecision(ExitAction.NONE, reason="no_exit_condition")


@dataclass(frozen=True)
class ExitExecutionResult:
    position_id: str
    action: str
    status: str
    reason: str
    quantity: float = 0.0
    remaining_quantity: float = 0.0
    order_id: Optional[str] = None
    stop_order_id: Optional[str] = None
