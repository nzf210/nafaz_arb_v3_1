"""Finalize a venue-refused Directional entry without halting future entries.

A definitive refusal proved no order exists, so the risk reservation is
released and a later signal may still execute. Persistence or state failures
still fall back to the executor's fail-closed emergency halt.
"""

from directional_order_records import record_rejected_entry


def finalize_rejected_entry(
    executor, position_id: str, exchange: str, symbol: str, side: str,
    quantity: float, client_order_id: str, order_type: str, reason: str,
):
    # Imported lazily to avoid a module cycle with directional_order_executor,
    # which imports this helper at module load.
    from directional_order_executor import DirectionalExecutionResult

    if not record_rejected_entry(
        executor, position_id, exchange, symbol, side, quantity,
        client_order_id, order_type, reason,
    ):
        return executor._mark_emergency(
            position_id, f"entry_rejected_persistence_failed:{reason}"
        )
    try:
        executor.position_manager.cancel_position(
            position_id, executor.risk_manager,
            {"reason": "entry_rejected_by_exchange"},
        )
    except Exception as exc:
        return executor._mark_emergency(
            position_id, f"entry_rejected_state_failed:{exc}:{reason}"
        )
    return DirectionalExecutionResult(
        position_id, "CANCELLED", f"entry_rejected:{reason}"
    )
