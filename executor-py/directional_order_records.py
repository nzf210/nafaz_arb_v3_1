"""Durable order-record persistence helpers for Directional execution.

Extracted from directional_order_executor.py to keep that file under the
SonarQube 500-line limit. These helpers only persist normalized order state;
they never place or cancel exchange orders.
"""

import logging

logger = logging.getLogger(__name__)


def record_close_order(executor, position_id: str, exchange: str, symbol: str, side: str,
                   requested_qty: float, order: dict) -> bool:
    if not isinstance(order, dict) or not order.get("id"):
        return False
    try:
        raw_filled = float(order.get("filled") or 0.0)
        filled_base = (
            executor.order_adapter._order_amount_to_base(symbol, raw_filled)
            if executor.order_adapter.market_type == "linear_perpetual"
            else raw_filled
        )
        return executor.db_store.upsert_directional_order({
        "position_id": position_id,
        "exchange": exchange,
        "exchange_order_id": str(order["id"]),
        "client_order_id": order.get("clientOrderId"),
        "order_role": "EMERGENCY_EXIT",
        "side": side,
        "order_type": str(order.get("type") or "market"),
        "requested_qty": requested_qty,
        "filled_qty": filled_base,
        "reduce_only": True,
        "trigger_price": None,
        "status": str(order.get("status") or "unknown"),
            "raw_response": order,
        })
    except Exception as exc:
        logger.exception(
            "failed to persist directional %s order %s for position %s: %s",
            "EMERGENCY_EXIT", order.get("id") if isinstance(order, dict) else None,
            position_id, exc,
        )
        return False

def _record_entry_failure(
    executor, position_id: str, exchange: str, symbol: str, side: str,
    quantity: float, client_order_id: str, order_type: str, error: str, status: str,
) -> bool:
    try:
        return bool(executor.db_store.upsert_directional_order({
            "position_id": position_id,
            "exchange": exchange,
            "exchange_order_id": None,
            "client_order_id": client_order_id,
            "order_role": "ENTRY",
            "side": side,
            "order_type": order_type,
            "requested_qty": quantity,
            "filled_qty": 0,
            "reduce_only": False,
            "trigger_price": None,
            "status": status,
            "raw_response": {"error": error, "symbol": symbol},
        }))
    except Exception as exc:
        logger.exception(
            "failed to persist %s directional ENTRY order %s for position %s: %s",
            status, client_order_id, position_id, exc,
        )
        return False


def record_unknown_entry(executor, position_id: str, exchange: str, symbol: str, side: str,
                         quantity: float, client_order_id: str, order_type: str, error: str) -> None:
    _record_entry_failure(
        executor, position_id, exchange, symbol, side, quantity,
        client_order_id, order_type, error, status="SUBMISSION_UNKNOWN",
    )


def record_rejected_entry(executor, position_id: str, exchange: str, symbol: str, side: str,
                          quantity: float, client_order_id: str, order_type: str,
                          error: str) -> bool:
    """Persist a venue-refused entry as ``rejected`` so it is never retried.

    ``load_unresolved_directional_entry_orders`` treats ``rejected`` as
    terminal, so a definitive refusal cannot keep the reconciliation loop
    marking the entry unresolved.
    """
    return _record_entry_failure(
        executor, position_id, exchange, symbol, side, quantity,
        client_order_id, order_type, error, status="rejected",
    )
