"""Bounded wait for a resting Directional entry order to fill.

Extracted from directional_order_executor.py to keep that module under the
500-line limit. This helper only polls and records order state; it never
places or cancels an exchange order.
"""

import logging

logger = logging.getLogger(__name__)

def await_entry_fill(
    executor, position_id: str, exchange: str, order, symbol: str, quantity: float,
):
    """Give a resting (postOnly) limit entry a bounded chance to fill.

    A passive limit was placed and then cancelled on the very next statement,
    so it could never fill and every low-urgency entry ended as
    entry_not_filled. Wait up to the configured window, then let the normal
    cancel/verify path run.
    """
    if executor.entry_fill_wait_seconds <= 0:
        return order
    waited = 0.0
    while order.status not in executor.TERMINAL_ORDER_STATES:
        if waited >= executor.entry_fill_wait_seconds:
            return order
        executor._sleep(executor.fill_poll_interval_seconds)
        waited += executor.fill_poll_interval_seconds
        try:
            order = executor.order_adapter.fetch_order(order.order_id, symbol, quantity)
        except Exception as exc:
            logger.warning(
                "entry fill poll failed for order %s: %s", order.order_id, exc
            )
            return order
        executor._record_order(position_id, exchange, order, "ENTRY")
    return order
