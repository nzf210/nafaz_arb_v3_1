"""Entry fee aggregation across all partial-fill and retry orders."""

import time
from typing import Any, Dict, Optional

from execution_unwind import _aggregate_order_trade_fees, _fetch_close_order_trades
from pnl import order_fee_usdt


def _resolve_entry_order_fees(
    client: Any, exchange: str, symbol: str, order: Optional[Dict[str, Any]]
) -> tuple[Optional[float], str]:
    """Resolve all retry-attempt fees; never count only the last partial order."""
    if not isinstance(order, dict):
        return None, "missing"
    attempts = order.get("attempt_orders")
    if not isinstance(attempts, list) or not attempts:
        attempts = [order]
    total = 0.0
    source = "actual"
    for attempt_order in attempts:
        if not isinstance(attempt_order, dict):
            return None, "missing"
        fee = order_fee_usdt(
            attempt_order,
            fill_price=attempt_order.get("average"),
            symbol=symbol,
        )
        if fee is None:
            order_id = attempt_order.get("id")
            since_ms = attempt_order.get("timestamp") or (
                int(time.time() * 1000) - 15_000
            )
            trades = _fetch_close_order_trades(
                client, exchange, order_id, symbol, since_ms
            )
            fee = _aggregate_order_trade_fees(
                trades, order_id, attempt_order, symbol, client=client
            )
        if fee is None:
            return None, "missing"
        total += fee
        if attempt_order.get("fee_source") == "historical_conversion":
            source = "historical_conversion"
    return total, source
