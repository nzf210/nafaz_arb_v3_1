"""Exchange-aware directional TP1, TP2, stop, and trailing lifecycle manager."""

from dataclasses import dataclass
import math
import time
from datetime import datetime, timezone
from typing import Any, Optional

from directional_exit_policy import ExitAction, evaluate_directional_exit
from directional_lifecycle import PositionState
from directional_protection import place_and_verify_protective_stop


@dataclass(frozen=True)
class ExitExecutionResult:
    position_id: str
    action: str
    status: str
    reason: str
    quantity: float = 0.0
    remaining_quantity: float = 0.0
    order_id: Optional[str] = None
    stop_order_id: Optional[str] = None


class DirectionalExitManager:
    def __init__(
        self,
        db_store: Any,
        position_manager: Any,
        risk_manager: Any,
        order_adapter: Any,
        protection_adapter: Any,
        redis_client: Any,
        stop_buffer_atr: float,
        quantity_step: float,
        minimum_quantity: float,
        tp1_fraction: Optional[float] = None,
        price_tolerance: float = 0.0,
        clock_ms=None,
    ):
        if not math.isfinite(stop_buffer_atr) or stop_buffer_atr <= 0:
            raise ValueError("stop_buffer_atr must be finite and > 0")
        if not math.isfinite(quantity_step) or quantity_step <= 0:
            raise ValueError("quantity_step must be finite and > 0")
        if not math.isfinite(minimum_quantity) or minimum_quantity <= 0:
            raise ValueError("minimum_quantity must be finite and > 0")
        if price_tolerance < 0 or not math.isfinite(price_tolerance):
            raise ValueError("price_tolerance must be finite and >= 0")
        if tp1_fraction is not None and (
            not math.isfinite(tp1_fraction) or not 0 < tp1_fraction < 1
        ):
            raise ValueError("tp1_fraction must be in (0, 1)")
        self.db_store = db_store
        self.position_manager = position_manager
        self.risk_manager = risk_manager
        self.order_adapter = order_adapter
        self.protection_adapter = protection_adapter
        self.redis = redis_client
        self.stop_buffer_atr = stop_buffer_atr
        self.quantity_step = quantity_step
        self.minimum_quantity = minimum_quantity
        self.tp1_fraction = tp1_fraction
        self.price_tolerance = price_tolerance
        self.clock_ms = clock_ms or (lambda: int(time.time() * 1000))

    def _halt(self, reason: str) -> None:
        current = self.redis.get("core:kill_switch_reason")
        if isinstance(current, bytes):
            current = current.decode("utf-8")
        if not current or str(current).startswith("auto:directional_exit:"):
            self.redis.set("core:kill_switch_reason", f"auto:directional_exit:{reason}")
        self.redis.set("core:kill_switch", "true")

    def _event(self, position_id: str, event_type: str, payload: dict) -> None:
        if not self.db_store.record_directional_event(position_id, event_type, payload):
            raise RuntimeError("directional exit event could not be persisted")

    def _update(self, position_id: str, fields: dict) -> None:
        if not self.db_store.update_directional_position(position_id, fields):
            raise RuntimeError("directional exit position update could not be persisted")

    def _record_normalized_order(self, position: dict, order: Any, role: str) -> bool:
        try:
            return self.db_store.upsert_directional_order({
                "position_id": position["position_id"],
                "exchange": position["exchange"],
                "exchange_order_id": order.order_id,
                "client_order_id": order.client_order_id or None,
                "order_role": role,
                "side": order.side,
                "order_type": order.order_type,
                "requested_qty": order.requested_quantity,
                "filled_qty": order.filled_quantity,
                "reduce_only": True,
                "trigger_price": None,
                "status": order.status,
                "raw_response": order.raw_response,
            })
        except Exception:
            return False

    def _record_raw_order(self, position: dict, order: dict, role: str) -> bool:
        if not isinstance(order, dict) or not order.get("id"):
            return False
        requested = float(order.get("amount") or position.get("quantity") or 0)
        filled = float(order.get("filled") or 0)
        if self.order_adapter.market_type == "linear_perpetual":
            requested = self.order_adapter._order_amount_to_base(position["symbol"], requested)
            filled = self.order_adapter._order_amount_to_base(position["symbol"], filled)
        try:
            return self.db_store.upsert_directional_order({
                "position_id": position["position_id"],
                "exchange": position["exchange"],
                "exchange_order_id": str(order["id"]),
                "client_order_id": order.get("clientOrderId"),
                "order_role": role,
                "side": str(order.get("side") or "").lower(),
                "order_type": str(order.get("type") or "market").lower(),
                "requested_qty": requested,
                "filled_qty": filled,
                "reduce_only": True,
                "trigger_price": None,
                "status": str(order.get("status") or "unknown").lower(),
                "raw_response": order,
            })
        except Exception:
            return False

    def _cancel_stop(self, position: dict) -> bool:
        order_id = position.get("exchange_stop_order_id")
        if not order_id:
            return True
        cancel = getattr(self.protection_adapter, "cancel_stop_order", None)
        if not callable(cancel) or not cancel(order_id, position["symbol"]):
            return False
        updater = getattr(self.db_store, "update_directional_order_status", None)
        if callable(updater) and not updater(order_id, "canceled"):
            self._halt("stop_cancel_persistence_failed")
        return True

    def _clear_stop_reference(self, position_id: str) -> bool:
        try:
            self._update(position_id, {
                "exchange_stop_order_id": None,
                "protection_status": "PENDING",
            })
            return True
        except Exception:
            self._halt("stop_reference_clear_failed")
            return False

    def _place_stop(self, position: dict, quantity: float, stop_price: float, client_id: str):
        result = place_and_verify_protective_stop(
            self.protection_adapter, position["symbol"], position["side"],
            quantity, stop_price, client_id, self.price_tolerance,
        )
        if not result.protected or result.order is None:
            if result.order is not None:
                cancel = getattr(self.protection_adapter, "cancel_stop_order", None)
                if callable(cancel):
                    try:
                        cancel(result.order.order_id, position["symbol"])
                    except Exception:
                        pass
            return None, result
        order = result.order
        if not self.db_store.upsert_directional_order({
            "position_id": position["position_id"],
            "exchange": position["exchange"],
            "exchange_order_id": order.order_id,
            "client_order_id": client_id,
            "order_role": "STOP_LOSS",
            "side": order.side,
            "order_type": order.order_type,
            "requested_qty": quantity,
            "filled_qty": 0,
            "reduce_only": order.reduce_only,
            "trigger_price": order.trigger_price,
            "status": order.status,
            "raw_response": {"verified": True, "reason": result.reason},
        }):
            cancel = getattr(self.protection_adapter, "cancel_stop_order", None)
            if callable(cancel):
                try:
                    cancel(order.order_id, position["symbol"])
                except Exception:
                    pass
            return None, result
        return order, result

    @staticmethod
    def _fee_usdt(raw_order: dict) -> tuple[float, bool]:
        fees = raw_order.get("fees")
        if not isinstance(fees, list):
            fee = raw_order.get("fee")
            fees = [fee] if isinstance(fee, dict) else []
        if not fees:
            return 0.0, False
        total = 0.0
        complete = True
        for fee in fees:
            if not isinstance(fee, dict) or fee.get("cost") is None:
                complete = False
                continue
            currency = str(fee.get("currency") or "").upper()
            if currency not in ("USDT", "USDC"):
                complete = False
                continue
            cost = float(fee["cost"])
            if not math.isfinite(cost) or cost < 0:
                complete = False
                continue
            total += cost
        return total, complete

    @staticmethod
    def _gross_pnl(position: dict, exit_price: Optional[float], quantity: float) -> float:
        entry = position.get("entry_price")
        if entry is None or exit_price is None:
            return 0.0
        entry, exit_price = float(entry), float(exit_price)
        if not math.isfinite(entry) or not math.isfinite(exit_price):
            return 0.0
        if position["side"] == "LONG":
            return (exit_price - entry) * quantity
        return (entry - exit_price) * quantity

    def _mark_emergency(self, position_id: str, reason: str) -> None:
        try:
            position = self.position_manager._load_position(position_id)
            if PositionState(position["status"]) != PositionState.EMERGENCY_EXIT:
                self.position_manager.transition(
                    position_id, PositionState.EMERGENCY_EXIT, {"reason": reason}
                )
        finally:
            self._halt(reason)

    def _emergency_close(self, position: dict, quantity: float, reason: str) -> ExitExecutionResult:
        self._mark_emergency(position["position_id"], reason)
        current_position = self.position_manager._load_position(position["position_id"])
        try:
            order, flat = self.order_adapter.close_position(
                current_position["symbol"], current_position["side"], quantity,
                current_position.get("pre_entry_base_balance"),
            )
        except Exception as exc:
            self._halt(f"emergency_close_uncertain:{exc}")
            return ExitExecutionResult(
                position["position_id"], "EMERGENCY_CLOSE", "EMERGENCY_EXIT",
                f"emergency_close_uncertain:{exc}", quantity,
            )
        if flat and order is None:
            try:
                self._event(position["position_id"], "EMERGENCY_POSITION_ALREADY_FLAT", {
                    "reason": reason, "pnl_status": "INCOMPLETE",
                })
                self._update(position["position_id"], {
                    "quantity": 0.0, "pnl_status": "INCOMPLETE",
                    "protection_status": "NOT_REQUIRED", "exchange_stop_order_id": None,
                    "exit_reason": reason,
                })
                self.position_manager.close_position(
                    position["position_id"], self.risk_manager,
                    {"exit_reason": reason, "exchange_flat_verified": True, "pnl_status": "INCOMPLETE"},
                )
            except Exception as exc:
                self._halt(f"already_flat_finalize_failed:{exc}")
                return ExitExecutionResult(
                    position["position_id"], "EMERGENCY_CLOSE", "EMERGENCY_EXIT",
                    "exchange_flat_but_database_finalize_failed",
                )
            return ExitExecutionResult(
                position["position_id"], "EMERGENCY_CLOSE", "CLOSED",
                "exchange_already_flat_pnl_incomplete", quantity, 0.0,
            )
        recorded = self._record_raw_order(position, order, "EMERGENCY_EXIT")
        if flat and recorded:
            raw_info = order.get("info") if isinstance(order.get("info"), dict) else {}
            average = order.get("average") or order.get("avgPrice") or raw_info.get("avgPrice")
            exit_price = float(average) if average not in (None, "") else None
            filled_raw = float(order.get("filled") or 0.0)
            filled_quantity = (
                self.order_adapter._order_amount_to_base(position["symbol"], filled_raw)
                if self.order_adapter.market_type == "linear_perpetual"
                else filled_raw
            )
            if filled_quantity > 0 and not self._record_pnl_event(
                current_position, str(order.get("id") or ""), exit_price, filled_quantity, order
            ):
                self._halt("emergency_close_pnl_event_persistence_failed")
                return ExitExecutionResult(
                    position["position_id"], "EMERGENCY_CLOSE", "EMERGENCY_EXIT",
                    "exchange_flat_but_pnl_event_persistence_failed", quantity,
                    order_id=str(order.get("id") or ""),
                )
            updates = self._finalize_pnl(
                current_position, exit_price, filled_quantity, order, reason, 0.0
            ) if filled_quantity > 0 else {
                "quantity": 0.0, "pnl_status": "INCOMPLETE", "exit_reason": reason,
            }
            updates.update({
                "protection_status": "NOT_REQUIRED",
                "exchange_stop_order_id": None,
            })
            try:
                self._update(position["position_id"], updates)
                self.position_manager.close_position(
                    position["position_id"], self.risk_manager,
                    {"exit_reason": reason, "emergency_close_verified": True},
                )
            except Exception as exc:
                self._halt(f"emergency_close_database_finalize_failed:{exc}")
                return ExitExecutionResult(
                    position["position_id"], "EMERGENCY_CLOSE", "EMERGENCY_EXIT",
                    "exchange_flat_but_database_finalize_failed", quantity,
                    order_id=str(order.get("id") or ""),
                )
            return ExitExecutionResult(
                position["position_id"], "EMERGENCY_CLOSE", "CLOSED",
                "emergency_close_verified", quantity, 0.0,
                str(order.get("id") or ""),
            )
        self._halt("emergency_close_not_verified_or_not_persisted")
        return ExitExecutionResult(
            position["position_id"], "EMERGENCY_CLOSE", "EMERGENCY_EXIT",
            "emergency_close_not_verified_or_not_persisted", quantity,
        )

    def retry_emergency_exit(self, position_id: str) -> ExitExecutionResult:
        position = self.position_manager._load_position(position_id)
        if PositionState(position["status"]) != PositionState.EMERGENCY_EXIT:
            return ExitExecutionResult(
                position_id, "EMERGENCY_RECOVERY", str(position["status"]),
                "position_is_not_in_emergency_exit",
            )
        unresolved_loader = getattr(self.db_store, "load_unresolved_directional_entry_orders", None)
        if callable(unresolved_loader):
            unresolved = [
                order for order in unresolved_loader()
                if str(order.get("position_id")) == str(position_id)
            ]
            if unresolved:
                reason = "entry_submission_still_unresolved"
                self._halt(reason)
                self._event(position_id, "EMERGENCY_RECOVERY_BLOCKED", {
                    "reason": reason,
                    "client_order_ids": [item.get("client_order_id") for item in unresolved],
                })
                return ExitExecutionResult(
                    position_id, "EMERGENCY_RECOVERY", "EMERGENCY_EXIT", reason,
                    float(position.get("quantity") or 0.0),
                )
        quantity = float(position.get("quantity") or 0.0)
        return self._emergency_close(
            position, quantity if quantity > 0 else None,
            "emergency_exit_recovery_retry",
        )

    def _record_pnl_event(
        self, position: dict, order_id: str, exit_price: Optional[float],
        quantity: float, raw_order: dict,
    ) -> bool:
        if not order_id:
            return False
        fee, fee_known = self._fee_usdt(raw_order)
        gross = self._gross_pnl(position, exit_price, quantity)
        recorder = getattr(self.db_store, "record_directional_pnl_event", None)
        if not callable(recorder):
            return False
        # Funding settlement is not yet reconciled from the exchange. Never
        # treat absent fees/funding as zero-cost verified PnL. Persist the event
        # as INCOMPLETE and halt further entries until reconciliation is added.
        persisted = bool(recorder(
            position_id=position["position_id"],
            exchange_order_id=str(order_id),
            utc_date=datetime.now(timezone.utc).date(),
            gross_pnl_usdt=gross,
            fee_usdt=fee,
            funding_usdt=0.0,
            pnl_status="INCOMPLETE",
        ))
        if persisted:
            reason = "directional_pnl_fee_unverified" if not fee_known else "directional_funding_unreconciled"
            self._halt(reason)
        return persisted

    def _finalize_pnl(
        self, position: dict, exit_price: Optional[float], quantity: float,
        raw_order: dict, exit_reason: str, remaining_quantity: float,
    ) -> dict:
        fee, fee_known = self._fee_usdt(raw_order)
        realized = float(position.get("realized_pnl_usdt") or 0.0)
        realized += self._gross_pnl(position, exit_price, quantity) - fee
        exit_fees = float(position.get("exit_fee_usdt") or 0.0) + fee
        return {
            "realized_pnl_usdt": realized,
            "exit_fee_usdt": exit_fees,
            "last_exit_price": exit_price,
            "pnl_status": "INCOMPLETE",
            "quantity": remaining_quantity,
            "exit_reason": exit_reason if remaining_quantity <= 1e-10 else position.get("exit_reason"),
            "closed_at_ms": self.clock_ms() if remaining_quantity <= 1e-10 else position.get("closed_at_ms"),
        }

    def process_update(
        self,
        position_id: str,
        current_price: float,
        regime: Any,
        atr_1h: float,
        swing_low_1h: Optional[float],
        swing_high_1h: Optional[float],
    ) -> ExitExecutionResult:
        try:
            return self._process_update(
                position_id, current_price, regime, atr_1h,
                swing_low_1h, swing_high_1h,
            )
        except Exception as exc:
            try:
                self._mark_emergency(position_id, f"directional_exit_manager_error:{exc}")
            except Exception:
                self._halt(f"directional_exit_manager_error:{exc}")
            return ExitExecutionResult(
                position_id, "EXIT_MANAGER_ERROR", "EMERGENCY_EXIT",
                f"directional_exit_manager_error:{exc}",
            )

    def _process_update(
        self,
        position_id: str,
        current_price: float,
        regime: Any,
        atr_1h: float,
        swing_low_1h: Optional[float],
        swing_high_1h: Optional[float],
    ) -> ExitExecutionResult:
        position = self.position_manager._load_position(position_id)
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
            stop_buffer_atr=self.stop_buffer_atr,
            quantity_step=self.quantity_step,
            minimum_quantity=self.minimum_quantity,
            tp1_fraction=self.tp1_fraction,
        )
        if decision.action == ExitAction.NONE:
            return ExitExecutionResult(position_id, decision.action.value, current_state.value, decision.reason)

        if decision.action == ExitAction.ACTIVATE_TRAILING:
            self._update(position_id, {"tp1_hit": True, "trailing_active": True})
            if current_state != PositionState.TRAILING:
                self.position_manager.transition(
                    position_id, PositionState.TRAILING, {"reason": decision.reason}
                )
            else:
                self._event(position_id, "TRAILING_ACTIVATED", {"reason": decision.reason})
            return ExitExecutionResult(position_id, decision.action.value, "TRAILING", decision.reason)

        if decision.action == ExitAction.PARTIAL_TP1:
            old_quantity = float(position["quantity"])
            if not self._cancel_stop(position):
                self._halt("tp1_stop_cancel_unverified")
                return ExitExecutionResult(
                    position_id, decision.action.value, current_state.value,
                    "existing_stop_cancel_unverified", 0, old_quantity,
                    stop_order_id=position.get("exchange_stop_order_id"),
                )
            if not self._clear_stop_reference(position_id):
                return self._emergency_close(position, old_quantity, "tp1_stop_reference_clear_failed")
            try:
                order = self.order_adapter.reduce_position(
                    position["symbol"], position["side"], decision.quantity,
                    position.get("pre_entry_base_balance"),
                )
            except Exception as exc:
                return self._emergency_close(position, old_quantity, f"tp1_reduce_failed:{exc}")
            if order.status not in ("closed", "canceled", "cancelled", "expired", "rejected"):
                self._mark_emergency(position_id, "tp1_reduce_order_remains_open")
                self._update(position_id, {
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
                self._mark_emergency(position_id, "tp1_reduce_overfilled_position")
                self._update(position_id, {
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
                stop, protection = self._place_stop(
                    position, old_quantity, float(position["current_sl"]), f"restore-{position_id}-sl"
                )
                if stop is None:
                    return self._emergency_close(position, old_quantity, "tp1_no_fill_and_stop_restore_failed")
                self._update(position_id, {"exchange_stop_order_id": stop.order_id})
                return ExitExecutionResult(
                    position_id, decision.action.value, current_state.value,
                    "tp1_not_filled_existing_position_reprotected", 0, old_quantity,
                    order.order_id, stop.order_id,
                )
            if not self._record_normalized_order(position, order, "TP1"):
                pnl_updates = self._finalize_pnl(
                    position, order.average_price, filled, order.raw_response, "TP1", remaining
                )
                pnl_updates.update({
                    "exchange_stop_order_id": None,
                    "protection_status": "FAILED",
                })
                self._update(position_id, pnl_updates)
                return self._emergency_close(
                    {**position, "quantity": remaining}, remaining,
                    "tp1_order_persistence_failed",
                )
            exit_price = order.average_price
            if not self._record_pnl_event(
                position, order.order_id, exit_price, filled, order.raw_response
            ):
                pnl_updates = self._finalize_pnl(
                    position, exit_price, filled, order.raw_response, "TP1", remaining
                )
                pnl_updates.update({
                    "exchange_stop_order_id": None,
                    "protection_status": "FAILED",
                })
                self._update(position_id, pnl_updates)
                return self._emergency_close(
                    {**position, "quantity": remaining}, remaining,
                    "tp1_pnl_event_persistence_failed",
                )
            pnl_updates = self._finalize_pnl(
                position, exit_price, filled, order.raw_response, "TP1", remaining
            )
            stop = None
            if remaining > 1e-10:
                stop, protection = self._place_stop(
                    position, remaining, float(position["current_sl"]), f"tp1-{position_id}-sl"
                )
                if stop is None:
                    pnl_updates.update({
                        "exchange_stop_order_id": None,
                        "protection_status": "FAILED",
                    })
                    self._update(position_id, pnl_updates)
                    return self._emergency_close(
                        {**position, "quantity": remaining}, remaining,
                        "tp1_partial_fill_but_remaining_position_unprotected",
                    )
                pnl_updates["exchange_stop_order_id"] = stop.order_id
                pnl_updates["protection_status"] = "VERIFIED"
            else:
                pnl_updates["exchange_stop_order_id"] = None
                pnl_updates["protection_status"] = "NOT_REQUIRED"
            pnl_updates.update({"tp1_hit": True, "trailing_active": True})
            self._update(position_id, pnl_updates)
            self.position_manager.transition(
                position_id, PositionState.PARTIAL_EXIT,
                {"filled_quantity": filled, "remaining_quantity": remaining, "exit_price": exit_price},
            )
            if remaining > 1e-10:
                self.position_manager.transition(
                    position_id, PositionState.TRAILING, {"reason": "tp1_partial_exit_complete"}
                )
                return ExitExecutionResult(
                    position_id, decision.action.value, "TRAILING", "tp1_partial_exit_complete",
                    filled, remaining, order.order_id, stop.order_id if stop else None,
                )
            self.position_manager.transition(
                position_id, PositionState.EXIT_PENDING, {"reason": "tp1_closed_full_quantity"}
            )
            self.position_manager.close_position(
                position_id, self.risk_manager, {"exit_reason": "TP1"}
            )
            return ExitExecutionResult(
                position_id, decision.action.value, "CLOSED", "tp1_closed_full_quantity",
                filled, 0, order.order_id,
            )

        if decision.action == ExitAction.UPDATE_TRAILING_STOP:
            if not self._cancel_stop(position):
                self._halt("trailing_stop_cancel_unverified")
                return ExitExecutionResult(
                    position_id, decision.action.value, current_state.value,
                    "existing_stop_cancel_unverified",
                    remaining_quantity=float(position["quantity"]),
                    stop_order_id=position.get("exchange_stop_order_id"),
                )
            if not self._clear_stop_reference(position_id):
                return self._emergency_close(
                    position, float(position["quantity"]), "trailing_stop_reference_clear_failed"
                )
            stop, protection = self._place_stop(
                position, float(position["quantity"]), float(decision.new_stop),
                f"trail-{position_id}-{self.clock_ms()}",
            )
            if stop is None:
                self._update(position_id, {
                    "exchange_stop_order_id": None,
                    "protection_status": "FAILED",
                })
                return self._emergency_close(
                    position, float(position["quantity"]), "trailing_stop_replacement_failed"
                )
            self._update(position_id, {
                "current_sl": decision.new_stop,
                "exchange_stop_order_id": stop.order_id,
                "protection_status": "VERIFIED",
                "trailing_active": True,
            })
            if current_state != PositionState.TRAILING:
                self.position_manager.transition(
                    position_id, PositionState.TRAILING,
                    {"new_stop": decision.new_stop, "reason": decision.reason},
                )
            else:
                self._event(position_id, "TRAILING_STOP_UPDATED", {
                    "new_stop": decision.new_stop, "reason": decision.reason,
                })
            return ExitExecutionResult(
                position_id, decision.action.value, "TRAILING", decision.reason,
                remaining_quantity=float(position["quantity"]), stop_order_id=stop.order_id,
            )

        if decision.action in (
            ExitAction.CLOSE_TP2, ExitAction.CLOSE_STOP, ExitAction.CLOSE_THESIS_INVALID,
        ):
            if not self._cancel_stop(position):
                self._halt("full_exit_stop_cancel_unverified")
                return ExitExecutionResult(
                    position_id, decision.action.value, current_state.value,
                    "existing_stop_cancel_unverified",
                    remaining_quantity=float(position["quantity"]),
                    stop_order_id=position.get("exchange_stop_order_id"),
                )
            if not self._clear_stop_reference(position_id):
                return self._emergency_close(
                    position, float(position["quantity"]), "full_exit_stop_reference_clear_failed"
                )
            self.position_manager.transition(
                position_id, PositionState.EXIT_PENDING, {"reason": decision.reason}
            )
            quantity = float(position["quantity"])
            try:
                order, flat = self.order_adapter.close_position(
                    position["symbol"], position["side"], quantity,
                    position.get("pre_entry_base_balance"),
                )
            except Exception as exc:
                self._mark_emergency(position_id, f"full_exit_failed:{exc}")
                return ExitExecutionResult(
                    position_id, decision.action.value, "EMERGENCY_EXIT",
                    f"full_exit_failed:{exc}", quantity,
                )
            recorded = self._record_raw_order(position, order, "EXIT")
            if not flat or not recorded:
                self._mark_emergency(position_id, "full_exit_not_verified_or_not_persisted")
                return ExitExecutionResult(
                    position_id, decision.action.value, "EMERGENCY_EXIT",
                    "full_exit_not_verified_or_not_persisted", quantity,
                    order_id=str(order.get("id") or ""),
                )
            raw_info = order.get("info") if isinstance(order.get("info"), dict) else {}
            average = order.get("average") or order.get("avgPrice") or raw_info.get("avgPrice")
            exit_price = float(average) if average not in (None, "") else None
            if not self._record_pnl_event(
                position, str(order.get("id") or ""), exit_price, quantity, order
            ):
                self._mark_emergency(position_id, "full_exit_pnl_event_persistence_failed")
                return ExitExecutionResult(
                    position_id, decision.action.value, "EMERGENCY_EXIT",
                    "full_exit_pnl_event_persistence_failed", quantity,
                    order_id=str(order.get("id") or ""),
                )
            pnl_updates = self._finalize_pnl(
                position, exit_price, quantity, order, decision.reason, 0.0
            )
            pnl_updates.update({
                "protection_status": "NOT_REQUIRED",
                "exchange_stop_order_id": None,
            })
            self._update(position_id, pnl_updates)
            self.position_manager.close_position(
                position_id, self.risk_manager,
                {"exit_reason": decision.reason, "exit_price": exit_price},
            )
            return ExitExecutionResult(
                position_id, decision.action.value, "CLOSED", decision.reason,
                quantity, 0.0, str(order.get("id") or ""),
            )

        return ExitExecutionResult(position_id, decision.action.value, current_state.value, "unsupported_exit_action")
