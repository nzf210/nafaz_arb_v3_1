"""Resolve Directional entry orders whose submission outcome is unknown.

Extracted from directional_order_executor.py to keep that file under the
SonarQube 500-line limit. Never resubmits an entry: it only reconciles the
existing order from exchange evidence and updates durable state idempotently.
"""

from directional_lifecycle import PositionState
from directional_rejection import order_record_is_definitive_rejection


def _record_raw_response(order_record: dict):
    raw = order_record.get("raw_response")
    return raw if isinstance(raw, dict) else {}


def _record_symbol(order_record: dict) -> str:
    raw = _record_raw_response(order_record)
    return str(order_record.get("symbol") or raw.get("symbol") or "")


def resolve_unknown_entry(executor, order_record: dict) -> str:
    """Resolve a SUBMISSION_UNKNOWN entry order from exchange evidence.

    Returns one of: "RESOLVED_FILLED", "RESOLVED_REJECTED",
    "RESOLVED_OPEN", "UNRESOLVED". Never resubmits the entry.
    """
    client_order_id = str(order_record.get("client_order_id") or "")
    symbol = _record_symbol(order_record)
    position_id = str(order_record.get("position_id") or "")
    requested = float(order_record.get("requested_qty") or 0.0)
    if not client_order_id or not position_id:
        return "UNRESOLVED"
    if not symbol:
        # The schema has no symbol column; a record without it can still be
        # settled when its stored venue error is a definitive refusal.
        return _reject_if_definitive(executor, order_record, position_id)
    lookup = getattr(executor.order_adapter, "fetch_order_by_client_id", None)
    if not callable(lookup):
        return _reject_if_definitive(executor, order_record, position_id)
    try:
        order = lookup(client_order_id, symbol, requested)
    except Exception:
        return _reject_if_definitive(executor, order_record, position_id)
    if order is None or not order.order_id:
        return _reject_if_definitive(executor, order_record, position_id)
    if not executor._record_order(position_id, str(order_record.get("exchange") or ""), order, "ENTRY"):
        executor._halt("unknown_entry_resolution_persistence_failed")
        return "UNRESOLVED"
    return _resolve_terminal_or_live(executor, order, position_id, requested)


def _reject_if_definitive(executor, order_record: dict, position_id: str) -> str:
    """Release an entry halt caused by a venue refusal that never filled."""
    if not order_record_is_definitive_rejection(order_record):
        return "UNRESOLVED"
    if not _mark_order_rejected(executor, order_record):
        executor._halt("unknown_entry_rejection_persistence_failed")
        return "UNRESOLVED"
    return _finalize_rejected_position(executor, position_id)


def _mark_order_rejected(executor, order_record: dict) -> bool:
    try:
        return bool(executor.db_store.upsert_directional_order({
            "position_id": order_record["position_id"],
            "exchange": order_record["exchange"],
            "exchange_order_id": order_record.get("exchange_order_id"),
            "client_order_id": order_record.get("client_order_id"),
            "order_role": order_record.get("order_role") or "ENTRY",
            "side": order_record["side"],
            "order_type": order_record.get("order_type") or "market",
            "requested_qty": order_record.get("requested_qty") or 0.0,
            "filled_qty": order_record.get("filled_qty") or 0.0,
            "reduce_only": bool(order_record.get("reduce_only", False)),
            "trigger_price": order_record.get("trigger_price"),
            "status": "rejected",
            "raw_response": _record_raw_response(order_record),
        }))
    except Exception:
        return False


def _finalize_rejected_position(executor, position_id: str) -> str:
    try:
        position = executor.position_manager._load_position(position_id)
        current = PositionState(position["status"])
        quantity = float(position.get("quantity") or 0.0)
    except Exception:
        return "UNRESOLVED"
    if quantity > 0:
        # Rejection evidence plus a recorded fill is contradictory: stay halted.
        return "UNRESOLVED"
    try:
        if current in (PositionState.RISK_APPROVED, PositionState.ENTRY_PENDING):
            executor.position_manager.cancel_position(
                position_id, executor.risk_manager,
                {"reason": "unknown_entry_resolved_rejected"},
            )
        elif current in (PositionState.EMERGENCY_EXIT, PositionState.EXIT_PENDING):
            executor.position_manager.close_position(
                position_id, executor.risk_manager,
                {"reason": "unknown_entry_resolved_rejected"},
            )
        else:
            return "UNRESOLVED"
    except Exception:
        return "UNRESOLVED"
    return "RESOLVED_REJECTED"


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
