"""Aggregation helpers for multi-attempt execution order results."""

import math
from typing import Any, Dict, List, Optional


def aggregate_retry_order_details(
    attempt_orders: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Build one fill-price view while preserving each exchange order for fee audit."""
    if not attempt_orders:
        return None
    raw_filled_total = 0.0
    total_quote_cost = 0.0
    prices_complete = True
    for attempt_order in attempt_orders:
        try:
            raw_filled = float(attempt_order.get("filled") or 0.0)
        except (TypeError, ValueError, OverflowError):
            prices_complete = False
            continue
        if not math.isfinite(raw_filled) or raw_filled < 0:
            prices_complete = False
            continue
        if raw_filled <= 0:
            continue
        raw_price = attempt_order.get("average")
        try:
            price = float(raw_price)
        except (TypeError, ValueError, OverflowError):
            price = 0.0
        if not math.isfinite(price) or price <= 0:
            raw_price = attempt_order.get("price")
            try:
                price = float(raw_price)
            except (TypeError, ValueError, OverflowError):
                price = 0.0
        if not math.isfinite(price) or price <= 0:
            prices_complete = False
        else:
            total_quote_cost += raw_filled * price
        raw_filled_total += raw_filled
    aggregate = dict(attempt_orders[-1])
    aggregate["attempt_orders"] = [dict(order) for order in attempt_orders]
    aggregate["filled"] = raw_filled_total
    if raw_filled_total > 0 and prices_complete:
        aggregate["average"] = total_quote_cost / raw_filled_total
    else:
        aggregate.pop("average", None)
    return aggregate
