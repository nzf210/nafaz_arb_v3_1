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
) -> float:
    values = (entry_price, atr_1h, buffer_atr)
    if not all(math.isfinite(v) and v > 0 for v in values):
        raise ValueError("entry, ATR, and ATR buffer must be finite and > 0")
    direction = side.strip().upper()
    if direction == "LONG":
        if swing_low is None or not math.isfinite(swing_low) or swing_low <= 0:
            raise ValueError("valid 1H swing low required for LONG stop")
        stop = swing_low - atr_1h * buffer_atr
        if not 0 < stop < entry_price:
            raise ValueError("calculated LONG stop must be positive and below entry")
        return stop
    if direction == "SHORT":
        if swing_high is None or not math.isfinite(swing_high) or swing_high <= entry_price:
            raise ValueError("valid 1H swing high above entry required for SHORT stop")
        stop = swing_high + atr_1h * buffer_atr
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
