"""5M candle urgency and chase control; never changes the 4H strategy direction."""

from dataclasses import dataclass
import math
from typing import Sequence

from directional_indicators import OHLCV, volume_ratio


@dataclass(frozen=True)
class ExecutionUrgencyConfig:
    volume_lookback: int
    body_threshold_pct: float
    volume_ratio_threshold: float
    max_chase_pct: float


@dataclass(frozen=True)
class ExecutionUrgency:
    accepted: bool
    urgency: float
    last_close: float
    reason: str


def calculate_5m_execution_urgency(
    closed_ohlcv: Sequence[OHLCV],
    side: str,
    entry_reference_price: float,
    config: ExecutionUrgencyConfig,
) -> ExecutionUrgency:
    direction = side.strip().upper()
    if direction not in ("BUY", "SELL"):
        raise ValueError("execution side must be BUY or SELL")
    values = (
        entry_reference_price, config.body_threshold_pct,
        config.volume_ratio_threshold, config.max_chase_pct,
    )
    if not all(math.isfinite(v) for v in values):
        raise ValueError("5M execution configuration must be finite")
    if (
        entry_reference_price <= 0 or config.volume_lookback < 1
        or config.body_threshold_pct <= 0 or config.volume_ratio_threshold <= 0
        or config.max_chase_pct <= 0
        or len(closed_ohlcv) <= config.volume_lookback
    ):
        raise ValueError("invalid or insufficient 5M execution inputs")
    latest = closed_ohlcv[-1]
    open_price, close_price, volume = latest[1], latest[4], latest[5]
    if not all(math.isfinite(v) for v in (open_price, close_price, volume)) or open_price <= 0:
        raise ValueError("invalid latest 5M candle")
    chase_pct = abs(close_price - entry_reference_price) / entry_reference_price * 100
    if chase_pct > config.max_chase_pct + 1e-12:
        return ExecutionUrgency(False, 0.0, close_price, "max_chase_distance_exceeded")

    volume_multiple = volume_ratio(closed_ohlcv, config.volume_lookback)
    aligned = (close_price > open_price) if direction == "BUY" else (close_price < open_price)
    if not aligned:
        return ExecutionUrgency(True, 0.0, close_price, "opposing_or_flat_5m_candle_passive_only")
    body_pct = abs(close_price - open_price) / open_price * 100
    body_strength = min(1.0, body_pct / config.body_threshold_pct)
    volume_strength = min(1.0, volume_multiple / config.volume_ratio_threshold)
    urgency = max(0.0, min(1.0, body_strength * volume_strength))
    return ExecutionUrgency(True, urgency, close_price, "aligned_5m_execution_momentum")
