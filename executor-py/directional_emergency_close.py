"""Emergency-close orchestration for directional entries.

Extracted from ``directional_order_executor.py`` to keep that module under the
SonarQube 500-line limit. The helper drives the exchange close through the
executor's order adapter and owns the position/risk finalization contract.
"""

from typing import Optional


def emergency_close(
    executor,
    position_id: str,
    exchange: str,
    symbol: str,
    position_side: str,
    quantity: float,
    entry_order_id: Optional[str],
    protection=None,
):
    # Imported lazily: directional_order_executor imports this module.
    from directional_order_executor import DirectionalExecutionResult

    try:
        current_position = executor.position_manager._load_position(position_id)
        close_order, flat = executor.order_adapter.close_position(
            symbol, position_side, quantity,
            current_position.get("pre_entry_base_balance"),
        )
    except Exception as exc:
        executor._halt(f"emergency_close_uncertain:{exc}")
        return DirectionalExecutionResult(
            position_id, "EMERGENCY_EXIT", "emergency_close_uncertain",
            quantity, entry_order_id, protection, False,
        )
    close_side = "sell" if position_side == "LONG" else "buy"
    if flat and close_order is None:
        try:
            if not executor.db_store.record_directional_event(
                position_id, "EMERGENCY_POSITION_ALREADY_FLAT",
                {"reason": "exchange_flat_verified", "pnl_status": "INCOMPLETE"},
            ):
                raise RuntimeError("already-flat event could not be persisted")
            if not executor.db_store.update_directional_position(position_id, {
                "quantity": 0.0, "pnl_status": "INCOMPLETE",
                "unrealized_pnl_usdt": 0.0,
                "protection_status": "NOT_REQUIRED", "exchange_stop_order_id": None,
            }):
                raise RuntimeError("already-flat position update could not be persisted")
            executor.position_manager.close_position(
                position_id, executor.risk_manager,
                {"exit_reason": "emergency_position_already_flat", "pnl_status": "INCOMPLETE"},
            )
        except Exception as exc:
            executor._halt(f"already_flat_finalize_failed:{exc}")
            return DirectionalExecutionResult(
                position_id, "CLOSED_RISK_RELEASE_PENDING",
                "exchange_flat_but_database_finalize_failed",
                quantity, entry_order_id, protection, True,
            )
        return DirectionalExecutionResult(
            position_id, "CLOSED", "exchange_already_flat_pnl_incomplete",
            quantity, entry_order_id, protection, True,
        )
    recorded = executor._record_close_order(
        position_id, exchange, symbol, close_side, quantity, close_order
    )
    if flat and recorded:
        try:
            executor.position_manager.close_position(
                position_id, executor.risk_manager,
                {"exit_reason": "emergency_close_verified"},
            )
        except Exception as exc:
            executor._halt(f"risk_release_after_close_failed:{exc}")
            return DirectionalExecutionResult(
                position_id, "CLOSED_RISK_RELEASE_PENDING",
                "position_flat_but_budget_release_failed",
                quantity, entry_order_id, protection, True,
            )
        return DirectionalExecutionResult(
            position_id, "CLOSED", "emergency_close_verified",
            quantity, entry_order_id, protection, True,
        )
    executor._halt("emergency_close_not_verified_or_not_persisted")
    return DirectionalExecutionResult(
        position_id, "EMERGENCY_EXIT", "emergency_close_not_verified_or_not_persisted",
        quantity, entry_order_id, protection, False,
    )
