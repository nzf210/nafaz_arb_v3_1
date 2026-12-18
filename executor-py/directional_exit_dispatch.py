"""Directional exit update dispatch: TP1, trailing, TP2, stop, thesis exits.

Extracted from directional_exit_manager.py to keep that file under the
SonarQube 500-line limit. Every branch keeps the original fail-closed
behaviour: stop cancel is verified first, persistence failures route to the
emergency close, and PnL status stays INCOMPLETE until fees/funding verify.
"""

from typing import Any, Dict, Optional

from directional_exit_policy import ExitAction, ExitExecutionResult, evaluate_directional_exit
from directional_lifecycle import PositionState
from directional_order_ids import new_client_order_id
from directional_stops import profit_lock_stop


def _profit_locked_stop(position: dict, stop_price: float) -> float:
    """Tighten a stop to the TP1 profit-lock floor when references are valid."""
    try:
        entry = float(position.get("entry_price"))
        tp1 = float(position.get("tp1_price"))
    except (TypeError, ValueError):
        return float(stop_price)
    try:
        return profit_lock_stop(
            str(position.get("side") or ""), entry, tp1, float(stop_price),
        )
    except ValueError:
        return float(stop_price)


def _stop_changed(current_stop: float, new_stop: float) -> bool:
    epsilon = max(1e-12, abs(current_stop) * 1e-9)
    return abs(new_stop - current_stop) > epsilon


def _cancel_failure_result(manager, position, current_state, decision, prefix: str):
    filled = manager._close_from_protective_stop(
        position, current_state, f"{prefix}_stop_filled"
    )
    if filled is not None:
        return filled
    manager._halt(f"{prefix}_stop_cancel_unverified")
    return ExitExecutionResult(
        position["position_id"], decision.action.value, current_state.value,
        "existing_stop_cancel_unverified", 0,
        float(position.get("quantity") or 0.0),
        stop_order_id=position.get("exchange_stop_order_id"),
    )


def process_update_dispatch(manager,
        position_id: str,
        current_price: float,
        regime: Any,
        atr_1h: float,
        swing_low_1h: Optional[float],
        swing_high_1h: Optional[float],
) -> ExitExecutionResult:
        position = manager.position_manager._load_position(position_id)
        current_state = PositionState(position["status"])
        if current_state not in (
            PositionState.PROTECTED, PositionState.PARTIAL_EXIT, PositionState.TRAILING,
        ):
            raise ValueError("only protected directional positions can be monitored for exit")
        decision = evaluate_directional_exit(
            side=position["side"],
            current_price=current_price,
            quantity=float(position["quantity"]),
            current_stop=float(position["current_sl"]),
            tp1_price=float(position["tp1_price"]),
            tp2_price=float(position["tp2_price"]) if position.get("tp2_price") is not None else None,
            tp1_hit=bool(position.get("tp1_hit", False)),
            trailing_active=bool(position.get("trailing_active", False)),
            regime=regime,
            atr_1h=atr_1h,
            swing_low_1h=swing_low_1h,
            swing_high_1h=swing_high_1h,
            stop_buffer_atr=manager.stop_buffer_atr,
            quantity_step=manager.quantity_step,
            minimum_quantity=manager.minimum_quantity,
            tp1_fraction=manager.tp1_fraction,
        )
        if decision.action == ExitAction.NONE:
            return ExitExecutionResult(position_id, decision.action.value, current_state.value, decision.reason)

        if decision.action == ExitAction.ACTIVATE_TRAILING:
            return _activate_trailing(manager, position_id, decision, current_state)

        if decision.action == ExitAction.PARTIAL_TP1:
            return _partial_tp1(manager, position_id, decision, current_state)

        if decision.action == ExitAction.UPDATE_TRAILING_STOP:
            return _update_trailing_stop(manager, position_id, decision, current_state)

        if decision.action in (
            ExitAction.CLOSE_TP2, ExitAction.CLOSE_STOP, ExitAction.CLOSE_THESIS_INVALID,
        ):
            return full_exit(manager, position_id, decision, current_state)


        return ExitExecutionResult(position_id, decision.action.value, current_state.value, "unsupported_exit_action")

def _activate_trailing(manager, position_id: str, decision, current_state) -> ExitExecutionResult:
    position = manager.position_manager._load_position(position_id)
    quantity = float(position["quantity"])
    current_stop = float(position["current_sl"])
    locked_stop = _profit_locked_stop(position, current_stop)
    stop_order_id = position.get("exchange_stop_order_id")
    if _stop_changed(current_stop, locked_stop):
        cancel_status = manager._cancel_stop(position)
        if cancel_status == "filled":
            return _cancel_failure_result(
                manager, position, current_state, decision, "trailing_activation",
            )
        if cancel_status != "canceled":
            manager._halt("trailing_activation_stop_cancel_unverified")
            return ExitExecutionResult(
                position_id, decision.action.value, current_state.value,
                "existing_stop_cancel_unverified", 0, quantity,
                stop_order_id=position.get("exchange_stop_order_id"),
            )
        if not manager._clear_stop_reference(position_id):
            return manager._emergency_close(
                position, quantity, "trailing_activation_stop_reference_clear_failed"
            )
        stop, protection = manager._place_stop(
            position, quantity, locked_stop, new_client_order_id("trail")
        )
        if stop is None:
            manager._update(position_id, {
                "exchange_stop_order_id": None,
                "protection_status": "FAILED",
            })
            return manager._emergency_close(
                position, quantity, "trailing_activation_stop_replacement_failed"
            )
        stop_order_id = stop.order_id
        manager._update(position_id, {
            "current_sl": locked_stop,
            "exchange_stop_order_id": stop_order_id,
            "protection_status": "VERIFIED",
            "trailing_active": True,
            "tp1_hit": True,
        })
    else:
        manager._update(position_id, {
            "trailing_active": True,
            "tp1_hit": True,
        })
    manager._event(position_id, "TRAILING_ACTIVATED", {
        "new_stop": locked_stop,
        "reason": decision.reason,
        "tp1_hit": True,
        "stop_replaced": _stop_changed(current_stop, locked_stop),
    })
    if current_state != PositionState.TRAILING:
        manager.position_manager.transition(
            position_id, PositionState.TRAILING,
            {"new_stop": locked_stop, "reason": decision.reason},
        )
    return ExitExecutionResult(
        position_id, decision.action.value, "TRAILING", decision.reason,
        remaining_quantity=quantity, stop_order_id=stop_order_id,
    )


def _partial_tp1(manager, position_id: str, decision, current_state) -> ExitExecutionResult:
    position = manager.position_manager._load_position(position_id)
    old_quantity = float(position["quantity"])
    cancel_status = manager._cancel_stop(position)
    if cancel_status == "filled":
        return _cancel_failure_result(manager, position, current_state, decision, "tp1")
    if cancel_status != "canceled":
        manager._halt("tp1_stop_cancel_unverified")
        return ExitExecutionResult(
            position_id, decision.action.value, current_state.value,
            "existing_stop_cancel_unverified", 0, old_quantity,
            stop_order_id=position.get("exchange_stop_order_id"),
        )
    if not manager._clear_stop_reference(position_id):
        return manager._emergency_close(position, old_quantity, "tp1_stop_reference_clear_failed")
    try:
        order = manager.order_adapter.reduce_position(
            position["symbol"], position["side"], decision.quantity,
            position.get("pre_entry_base_balance"),
        )
    except Exception as exc:
        return manager._emergency_close(position, old_quantity, f"tp1_reduce_failed:{exc}")
    if order.status not in ("closed", "canceled", "cancelled", "expired", "rejected"):
        manager._mark_emergency(position_id, "tp1_reduce_order_remains_open")
        manager._update(position_id, {
            "exchange_stop_order_id": None,
            "protection_status": "FAILED",
        })
        return ExitExecutionResult(
            position_id, decision.action.value, "EMERGENCY_EXIT",
            "tp1_reduce_order_remains_open", float(order.filled_quantity),
            max(0.0, old_quantity - float(order.filled_quantity)), order.order_id,
        )
    filled = float(order.filled_quantity)
    if filled > old_quantity + 1e-9:
        manager._mark_emergency(position_id, "tp1_reduce_overfilled_position")
        manager._update(position_id, {
            "quantity": 0.0,
            "exchange_stop_order_id": None,
            "protection_status": "FAILED",
            "pnl_status": "INCOMPLETE",
        })
        return ExitExecutionResult(
            position_id, decision.action.value, "EMERGENCY_EXIT",
            "tp1_reduce_overfilled_position", filled, 0.0, order.order_id,
        )
    remaining = max(0.0, old_quantity - filled)
    if filled <= 0:
        stop, protection = manager._place_stop(
            position, old_quantity, float(position["current_sl"]), new_client_order_id("rest")
        )
        if stop is None:
            return manager._emergency_close(position, old_quantity, "tp1_no_fill_and_stop_restore_failed")
        manager._update(position_id, {"exchange_stop_order_id": stop.order_id})
        return ExitExecutionResult(
            position_id, decision.action.value, current_state.value,
            "tp1_not_filled_existing_position_reprotected", 0, old_quantity,
            order.order_id, stop.order_id,
        )
    if not manager._record_normalized_order(position, order, "TP1"):
        pnl_updates = manager._finalize_pnl(
            position, order.average_price, filled, order.raw_response, "TP1", remaining
        )
        pnl_updates.update({
            "exchange_stop_order_id": None,
            "protection_status": "FAILED",
        })
        manager._update(position_id, pnl_updates)
        return manager._emergency_close(
            {**position, "quantity": remaining}, remaining,
            "tp1_order_persistence_failed",
        )
    exit_price = order.average_price
    if not manager._record_pnl_event(
        position, order.order_id, exit_price, filled, order.raw_response
    ):
        pnl_updates = manager._finalize_pnl(
            position, exit_price, filled, order.raw_response, "TP1", remaining
        )
        pnl_updates.update({
            "exchange_stop_order_id": None,
            "protection_status": "FAILED",
        })
        manager._update(position_id, pnl_updates)
        return manager._emergency_close(
            {**position, "quantity": remaining}, remaining,
            "tp1_pnl_event_persistence_failed",
        )
    pnl_updates = manager._finalize_pnl(
        position, exit_price, filled, order.raw_response, "TP1", remaining
    )
    locked_stop = _profit_locked_stop(position, float(position["current_sl"]))
    stop = None
    if remaining > 1e-10:
        stop, protection = manager._place_stop(
            position, remaining, locked_stop, new_client_order_id("tp1")
        )
        if stop is None:
            pnl_updates.update({
                "exchange_stop_order_id": None,
                "protection_status": "FAILED",
            })
            manager._update(position_id, pnl_updates)
            return manager._emergency_close(
                {**position, "quantity": remaining}, remaining,
                "tp1_partial_fill_but_remaining_position_unprotected",
            )
        pnl_updates["exchange_stop_order_id"] = stop.order_id
        pnl_updates["protection_status"] = "VERIFIED"
        pnl_updates["current_sl"] = locked_stop
    else:
        pnl_updates["exchange_stop_order_id"] = None
        pnl_updates["protection_status"] = "NOT_REQUIRED"
    pnl_updates.update({"tp1_hit": True, "trailing_active": True})
    manager._update(position_id, pnl_updates)
    manager.position_manager.transition(
        position_id, PositionState.PARTIAL_EXIT,
        {"filled_quantity": filled, "remaining_quantity": remaining,
         "exit_price": exit_price, "locked_stop": locked_stop},
    )
    if remaining > 1e-10:
        manager._event(position_id, "TP1_PROFIT_LOCKED", {
            "filled_quantity": filled,
            "remaining_quantity": remaining,
            "exit_price": exit_price,
            "previous_stop": float(position["current_sl"]),
            "locked_stop": locked_stop,
        })
        manager.position_manager.transition(
            position_id, PositionState.TRAILING, {"reason": "tp1_partial_exit_complete"}
        )
        return ExitExecutionResult(
            position_id, decision.action.value, "TRAILING", "tp1_partial_exit_complete",
            filled, remaining, order.order_id, stop.order_id if stop else None,
        )
    manager.position_manager.transition(
        position_id, PositionState.EXIT_PENDING, {"reason": "tp1_closed_full_quantity"}
    )
    manager.position_manager.close_position(
        position_id, manager.risk_manager,
        {
            "exit_reason": "TP1", "exit_price": exit_price,
            "pnl_status": pnl_updates.get("pnl_status"),
            "closed_at_ms": pnl_updates.get("closed_at_ms"),
        },
    )
    return ExitExecutionResult(
        position_id, decision.action.value, "CLOSED", "tp1_closed_full_quantity",
        filled, 0, order.order_id,
    )

def _update_trailing_stop(manager, position_id: str, decision, current_state) -> ExitExecutionResult:
    position = manager.position_manager._load_position(position_id)
    quantity = float(position["quantity"])
    current_stop = float(position["current_sl"])
    new_stop = _profit_locked_stop(position, float(decision.new_stop))
    if not _stop_changed(current_stop, new_stop):
        if not bool(position.get("trailing_active")):
            manager._update(position_id, {"trailing_active": True})
        if current_state != PositionState.TRAILING:
            manager.position_manager.transition(
                position_id, PositionState.TRAILING,
                {"new_stop": current_stop, "reason": "trailing_stop_unchanged"},
            )
        return ExitExecutionResult(
            position_id, decision.action.value, "TRAILING",
            "trailing_stop_unchanged",
            remaining_quantity=quantity,
            stop_order_id=position.get("exchange_stop_order_id"),
        )
    cancel_status = manager._cancel_stop(position)
    if cancel_status == "filled":
        return _cancel_failure_result(manager, position, current_state, decision, "trailing")
    if cancel_status != "canceled":
        manager._halt("trailing_stop_cancel_unverified")
        return ExitExecutionResult(
            position_id, decision.action.value, current_state.value,
            "existing_stop_cancel_unverified",
            remaining_quantity=quantity,
            stop_order_id=position.get("exchange_stop_order_id"),
        )
    if not manager._clear_stop_reference(position_id):
        return manager._emergency_close(
            position, quantity, "trailing_stop_reference_clear_failed"
        )
    stop, protection = manager._place_stop(
        position, quantity, new_stop, new_client_order_id("trail"),
    )
    if stop is None:
        manager._update(position_id, {
            "exchange_stop_order_id": None,
            "protection_status": "FAILED",
        })
        return manager._emergency_close(
            position, quantity, "trailing_stop_replacement_failed"
        )
    manager._update(position_id, {
        "current_sl": new_stop,
        "exchange_stop_order_id": stop.order_id,
        "protection_status": "VERIFIED",
        "trailing_active": True,
    })
    if current_state != PositionState.TRAILING:
        manager.position_manager.transition(
            position_id, PositionState.TRAILING,
            {"new_stop": new_stop, "reason": decision.reason},
        )
    else:
        manager._event(position_id, "TRAILING_STOP_UPDATED", {
            "new_stop": new_stop, "reason": decision.reason,
        })
    return ExitExecutionResult(
        position_id, decision.action.value, "TRAILING", decision.reason,
        remaining_quantity=quantity, stop_order_id=stop.order_id,
    )

def full_exit(manager, position_id: str, decision, current_state) -> ExitExecutionResult:
    position = manager.position_manager._load_position(position_id)
    cancel_status = manager._cancel_stop(position)
    if cancel_status == "filled":
        return _cancel_failure_result(manager, position, current_state, decision, "full_exit")
    if cancel_status != "canceled":
        manager._halt("full_exit_stop_cancel_unverified")
        return ExitExecutionResult(
            position_id, decision.action.value, current_state.value,
            "existing_stop_cancel_unverified",
            remaining_quantity=float(position["quantity"]),
            stop_order_id=position.get("exchange_stop_order_id"),
        )
    if not manager._clear_stop_reference(position_id):
        return manager._emergency_close(
            position, float(position["quantity"]), "full_exit_stop_reference_clear_failed"
        )
    manager.position_manager.transition(
        position_id, PositionState.EXIT_PENDING, {"reason": decision.reason}
    )
    quantity = float(position["quantity"])
    try:
        order, flat = manager.order_adapter.close_position(
            position["symbol"], position["side"], quantity,
            position.get("pre_entry_base_balance"),
        )
    except Exception as exc:
        manager._mark_emergency(position_id, f"full_exit_failed:{exc}")
        return ExitExecutionResult(
            position_id, decision.action.value, "EMERGENCY_EXIT",
            f"full_exit_failed:{exc}", quantity,
        )
    recorded = manager._record_raw_order(position, order, "EXIT")
    if not flat or not recorded:
        manager._mark_emergency(position_id, "full_exit_not_verified_or_not_persisted")
        return ExitExecutionResult(
            position_id, decision.action.value, "EMERGENCY_EXIT",
            "full_exit_not_verified_or_not_persisted", quantity,
            order_id=str(order.get("id") or ""),
        )
    raw_info = order.get("info") if isinstance(order.get("info"), dict) else {}
    average = order.get("average") or order.get("avgPrice") or raw_info.get("avgPrice")
    exit_price = float(average) if average not in (None, "") else None
    if not manager._record_pnl_event(
        position, str(order.get("id") or ""), exit_price, quantity, order,
        include_entry_fee=True,
    ):
        manager._mark_emergency(position_id, "full_exit_pnl_event_persistence_failed")
        return ExitExecutionResult(
            position_id, decision.action.value, "EMERGENCY_EXIT",
            "full_exit_pnl_event_persistence_failed", quantity,
            order_id=str(order.get("id") or ""),
        )
    pnl_updates = manager._finalize_pnl(
        position, exit_price, quantity, order, decision.reason, 0.0
    )
    pnl_updates.update({
        "protection_status": "NOT_REQUIRED",
        "exchange_stop_order_id": None,
    })
    manager._update(position_id, pnl_updates)
    manager.position_manager.close_position(
        position_id, manager.risk_manager,
        {
            "exit_reason": decision.reason, "exit_price": exit_price,
            "pnl_status": pnl_updates.get("pnl_status"),
            "closed_at_ms": pnl_updates.get("closed_at_ms"),
        },
    )
    return ExitExecutionResult(
        position_id, decision.action.value, "CLOSED", decision.reason,
        quantity, 0.0, str(order.get("id") or ""),
    )
