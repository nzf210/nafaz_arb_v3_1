"""Resolve Directional entry orders whose submission outcome is unknown.

Extracted from directional_order_executor.py to keep that file under the
SonarQube 500-line limit. Never resubmits an entry: it only reconciles the
existing order from exchange evidence and updates durable state idempotently.
"""

from directional_lifecycle import PositionState


def resolve_unknown_entry(executor, order_record: dict) -> str:
    """Resolve a SUBMISSION_UNKNOWN entry order from exchange evidence.

    Returns one of: "RESOLVED_FILLED", "RESOLVED_REJECTED",
    "RESOLVED_OPEN", "UNRESOLVED". Never resubmits the entry.
    """
    client_order_id = str(order_record.get("client_order_id") or "")
    symbol = str(order_record.get("symbol") or "")
    position_id = str(order_record.get("position_id") or "")
    requested = float(order_record.get("requested_qty") or 0.0)
    if not client_order_id or not symbol or not position_id:
        return "UNRESOLVED"
    lookup = getattr(executor.order_adapter, "fetch_order_by_client_id", None)
    if not callable(lookup):
        return "UNRESOLVED"
    try:
        order = lookup(client_order_id, symbol, requested)
    except Exception:
        return "UNRESOLVED"
    if order is None or not order.order_id:
        return "UNRESOLVED"
    if not executor._record_order(position_id, str(order_record.get("exchange") or ""), order, "ENTRY"):
        executor._halt("unknown_entry_resolution_persistence_failed")
        return "UNRESOLVED"
    return _resolve_terminal_or_live(executor, order, position_id, requested)


def _resolve_terminal_or_live(executor, order, position_id: str, requested: float) -> str:
    filled = float(order.filled_quantity)
    if order.status in executor.TERMINAL_ORDER_STATES:
        return _resolve_terminal(executor, order, position_id, filled)
    return _resolve_live(executor, order, position_id, requested)


def _resolve_terminal(executor, order, position_id: str, filled: float) -> str:
    if filled > 0:
        if not executor._persist_filled_exposure(position_id, order, filled):
            executor._halt("unknown_entry_fill_persistence_failed")
            return "UNRESOLVED"
        executor.position_manager.transition(
            position_id, PositionState.POSITION_OPEN,
            {"filled_quantity": filled, "resolved_from_unknown": True},
        )
        # Persisted exposure must never stay unprotected: the caller is
        # responsible for placing and verifying a protective stop using the
        # position's initial stop before the position is treated as safe.
        return "RESOLVED_FILLED_PROTECTION_PENDING"
    executor.position_manager.cancel_position(
        position_id, executor.risk_manager,
        {"reason": "unknown_entry_resolved_rejected"},
    )
    return "RESOLVED_REJECTED"


def _resolve_live(executor, order, position_id: str, requested: float) -> str:
    # Order is still live: cancel and verify before any further decision.
    try:
        executor.order_adapter.cancel_entry(order.order_id, order.symbol)
        final = executor.order_adapter.fetch_order(order.order_id, order.symbol, requested)
    except Exception:
        executor._halt("unknown_entry_cancel_unverified")
        return "UNRESOLVED"
    if final.status not in executor.TERMINAL_ORDER_STATES:
        executor._halt("unknown_entry_still_open_after_cancel")
        return "UNRESOLVED"
    final_filled = float(final.filled_quantity)
    if final_filled > 0:
        if not executor._persist_filled_exposure(position_id, final, final_filled):
            executor._halt("unknown_entry_final_fill_persistence_failed")
            return "UNRESOLVED"
        executor.position_manager.transition(
            position_id, PositionState.POSITION_OPEN,
            {"filled_quantity": final_filled, "resolved_from_unknown": True},
        )
        return "RESOLVED_FILLED_PROTECTION_PENDING"
    executor.position_manager.cancel_position(
        position_id, executor.risk_manager,
        {"reason": "unknown_entry_cancelled_without_fill"},
    )
    return "RESOLVED_REJECTED"
