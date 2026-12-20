"""ATR-buffered initial stops and monotonic trailing-stop updates."""

import math
from typing import Optional


def calculate_initial_stop(
    side: str,
    entry_price: float,
    swing_low: Optional[float],
    swing_high: Optional[float],
    atr_1h: float,
    buffer_atr: float,
    min_distance: float = 0.0,
) -> float:
    values = (entry_price, atr_1h, buffer_atr)
    if not all(math.isfinite(v) and v > 0 for v in values):
        raise ValueError("entry, ATR, and ATR buffer must be finite and > 0")
    if not math.isfinite(min_distance) or min_distance < 0:
        raise ValueError("minimum stop distance must be finite and >= 0")
    direction = side.strip().upper()
    if direction == "LONG":
        if swing_low is None or not math.isfinite(swing_low) or swing_low <= 0:
            raise ValueError("valid 1H swing low required for LONG stop")
        # The 1H swing + ATR buffer can sit inside the regime timeframe's own
        # noise (SOXS: 0.19 x 4H ATR), so the stop is widened to a minimum
        # distance when the caller supplies one.
        stop = min(swing_low - atr_1h * buffer_atr, entry_price - min_distance)
        if not 0 < stop < entry_price:
            raise ValueError("calculated LONG stop must be positive and below entry")
        return stop
    if direction == "SHORT":
        if swing_high is None or not math.isfinite(swing_high) or swing_high <= entry_price:
            raise ValueError("valid 1H swing high above entry required for SHORT stop")
        stop = max(swing_high + atr_1h * buffer_atr, entry_price + min_distance)
        if stop <= entry_price:
            raise ValueError("calculated SHORT stop must be above entry")
        return stop
    raise ValueError("side must be LONG or SHORT")


def tighten_trailing_stop(side: str, current_stop: float, proposed_stop: float) -> float:
    if not all(math.isfinite(v) and v > 0 for v in (current_stop, proposed_stop)):
        raise ValueError("stop prices must be finite and > 0")
    direction = side.strip().upper()
    if direction == "LONG":
        return max(current_stop, proposed_stop)
    if direction == "SHORT":
        return min(current_stop, proposed_stop)
    raise ValueError("side must be LONG or SHORT")


# After TP1 locks part of the trade, keep a slice of the already-earned move
# protected instead of leaving the remaining runner at the original loss stop.
DEFAULT_PROFIT_LOCK_RATIO = 0.25


def profit_lock_stop(
    side: str,
    entry_price: float,
    tp1_price: float,
    current_stop: float,
    lock_ratio: float = DEFAULT_PROFIT_LOCK_RATIO,
) -> float:
    """Return the tighter of current stop and a TP1 profit-lock stop.

    The lock is a fraction of the entry->TP1 move beyond entry (never worse
    than breakeven). Invalid/missing reference prices leave the stop unchanged.
    """
    direction = side.strip().upper()
    if direction not in ("LONG", "SHORT"):
        raise ValueError("side must be LONG or SHORT")
    if not all(math.isfinite(v) for v in (entry_price, tp1_price, current_stop, lock_ratio)):
        return current_stop
    if entry_price <= 0 or tp1_price <= 0 or current_stop <= 0 or not 0 <= lock_ratio <= 1:
        return current_stop
    if direction == "LONG":
        if tp1_price <= entry_price:
            return current_stop
        locked = entry_price + (tp1_price - entry_price) * lock_ratio
    else:
        if tp1_price >= entry_price:
            return current_stop
        locked = entry_price - (entry_price - tp1_price) * lock_ratio
    if not math.isfinite(locked) or locked <= 0:
        return current_stop
    return tighten_trailing_stop(direction, current_stop, locked)
