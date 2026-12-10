"""Mark-to-market valuation helpers for open directional positions."""

import math
from typing import Any, Optional


def unrealized_pnl_usdt(position: dict, current_price: Any) -> Optional[float]:
    """Return gross unrealized PnL in quote currency, or None when unknown.

    Kept separate from realized accounting: this is only a monitoring value
    persisted while the position is open.
    """
    side = str(position.get("side") or "").upper()
    entry = position.get("entry_price")
    quantity = position.get("quantity")
    if side not in ("LONG", "SHORT") or entry is None or quantity is None:
        return None
    try:
        entry = float(entry)
        quantity = float(quantity)
        current_price = float(current_price)
    except (TypeError, ValueError):
        return None
    values = (entry, quantity, current_price)
    if not all(math.isfinite(value) for value in values):
        return None
    if entry <= 0 or quantity <= 0:
        return None
    if side == "LONG":
        return (current_price - entry) * quantity
    return (entry - current_price) * quantity
