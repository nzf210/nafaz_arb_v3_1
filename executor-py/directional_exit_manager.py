"""Exchange-aware directional TP1, TP2, stop, and trailing lifecycle manager."""

from dataclasses import dataclass
import math
import time
from typing import Any, Optional

from directional_exit_dispatch import full_exit, process_update_dispatch
from directional_exit_policy import (
    ExitAction, ExitDecision, ExitExecutionResult, evaluate_directional_exit,
)
from directional_fees import extract_fee_usdt
from directional_lifecycle import PositionState
from directional_pnl_accounting import (
    finalize_pnl, order_reference_price, record_pnl_event,
)
from directional_protection import place_and_verify_protective_stop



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
        funding_provider=None,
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
        # Optional callable(position, opened_at_ms, closed_at_ms) -> funding USDT.
        # When absent or returning None, futures PnL stays INCOMPLETE.
        self.funding_provider = funding_provider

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
        info = order.get("info") if isinstance(order.get("info"), dict) else {}
        try:
            side = self.order_adapter._normalize_side(order, info)
        except Exception:
            side = "sell" if str(position["side"]).upper() == "LONG" else "buy"
        try:
            return self.db_store.upsert_directional_order({
                "position_id": position["position_id"],
                "exchange": position["exchange"],
                "exchange_order_id": str(order["id"]),
                "client_order_id": order.get("clientOrderId"),
                "order_role": role,
                "side": side,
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
        return extract_fee_usdt(raw_order)

    @staticmethod
    def _order_reference_price(raw_order: Any) -> Optional[float]:
        return order_reference_price(raw_order)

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
            halt_reason = f"emergency_close_uncertain:{exc}"
            self._halt(halt_reason)
            try:
                self._event(position["position_id"], "EMERGENCY_CLOSE_UNCERTAIN", {
                    "reason": halt_reason,
                })
            except Exception:
                pass
            return ExitExecutionResult(
                position["position_id"], "EMERGENCY_CLOSE", "EMERGENCY_EXIT",
                f"emergency_close_uncertain:{exc}", quantity,
            )
        if flat and order is None:
            stop_backfill = (
                self._backfill_stop_fill_pnl(position, current_position, reason)
                or self._backfill_close_order_pnl(position, current_position, reason)
            )
            if stop_backfill:
                stop_backfill.update({
                    "quantity": 0.0, "protection_status": "NOT_REQUIRED",
                    "exchange_stop_order_id": None,
                })
                self._update(position["position_id"], stop_backfill)
                self.position_manager.close_position(
                    position["position_id"], self.risk_manager,
                    {"exit_reason": reason, "exchange_flat_verified": True, "pnl_status": "VERIFIED"},
                )
                return ExitExecutionResult(
                    position["position_id"], "EMERGENCY_CLOSE", "CLOSED",
                    "protective_stop_fill_backfilled", quantity, float(stop_backfill.get("realized_pnl_usdt") or 0.0),
                )
            try:
                self._event(position["position_id"], "EMERGENCY_POSITION_ALREADY_FLAT", {
                    "reason": reason, "pnl_status": "INCOMPLETE",
                })
                self._update(position["position_id"], {
                    "quantity": 0.0, "pnl_status": "INCOMPLETE",
                    "unrealized_pnl_usdt": 0.0,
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
            exit_price = self._order_reference_price(order)
            filled_raw = float(order.get("filled") or 0.0)
            filled_quantity = (
                self.order_adapter._order_amount_to_base(position["symbol"], filled_raw)
                if self.order_adapter.market_type == "linear_perpetual"
                else filled_raw
            )
            quantity_inferred = False
            if filled_quantity <= 1e-12:
                # The exchange confirmed the position is flat, so the tracked
                # quantity was closed even when the order payload omits fill
                # details. Account for it as ESTIMATED instead of silently
                # closing the position with no PnL record at all.
                tracked = float(current_position.get("quantity") or 0.0)
                if tracked > 1e-12:
                    filled_quantity = tracked
                    quantity_inferred = True
            if filled_quantity > 0 and exit_price is not None:
                if not self._record_pnl_event(
                    current_position, str(order.get("id") or ""), exit_price,
                    filled_quantity, order, quantity_inferred=quantity_inferred,
                    include_entry_fee=True,
                ):
                    self._halt("emergency_close_pnl_event_persistence_failed")
                    return ExitExecutionResult(
                        position["position_id"], "EMERGENCY_CLOSE", "EMERGENCY_EXIT",
                        "exchange_flat_but_pnl_event_persistence_failed", quantity,
                        order_id=str(order.get("id") or ""),
                    )
                updates = self._finalize_pnl(
                    current_position, exit_price, filled_quantity, order, reason, 0.0,
                    fill_verified=not quantity_inferred,
                )
            else:
                # No trustworthy exit price or quantity: keep the position PnL
                # INCOMPLETE, but leave an explicit audit trail instead of a
                # NULL realized PnL with no explanation.
                try:
                    self._event(position["position_id"], "EMERGENCY_CLOSE_PNL_UNAVAILABLE", {
                        "reason": reason,
                        "exit_price": exit_price,
                        "closed_quantity": filled_quantity,
                        "quantity_inferred": quantity_inferred,
                        "pnl_status": "INCOMPLETE",
                    })
                except Exception as exc:
                    self._halt(f"emergency_close_pnl_gap_unrecorded:{exc}")
                updates = {
                    "quantity": 0.0, "pnl_status": "INCOMPLETE",
                    "unrealized_pnl_usdt": 0.0, "exit_reason": reason,
                    "last_exit_price": exit_price,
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

    def _resolve_funding(self, position: dict, closed_at_ms: int) -> tuple[float, bool]:
        from directional_fees import resolve_funding_usdt
        return resolve_funding_usdt(self.funding_provider, position, closed_at_ms)

    def _record_pnl_event(
        self, position: dict, order_id: str, exit_price: Optional[float],
        quantity: float, raw_order: dict, quantity_inferred: bool = False,
        include_entry_fee: bool = False,
    ) -> bool:
        persisted, _status, halt_reason = record_pnl_event(
            self.db_store, position, order_id, exit_price, quantity, raw_order,
            self.funding_provider, self.clock_ms,
            quantity_inferred=quantity_inferred,
            include_entry_fee=include_entry_fee,
        )
        if halt_reason:
            self._halt(halt_reason)
        return persisted

    def _finalize_pnl(
        self, position: dict, exit_price: Optional[float], quantity: float,
        raw_order: dict, exit_reason: str, remaining_quantity: float,
        fill_verified: bool = True,
    ) -> dict:
        return finalize_pnl(
            position, exit_price, quantity, raw_order, exit_reason,
            remaining_quantity, self.funding_provider, self.clock_ms,
            fill_verified=fill_verified,
        )

    def _backfill_close_order_pnl(self, position: dict, current_position: dict, reason: str) -> dict:
        """Recover exit PnL from an already-filled close order.

        When the venue stop never existed (protection failed) the emergency
        close still filled; only the flat readback failed, so the row was left
        INCOMPLETE with no PnL. The persisted close order carries the real fill
        price, quantity, and fee, so the close can be recorded as VERIFIED.
        """
        loader = getattr(self.db_store, "load_directional_close_orders", None)
        if not callable(loader):
            return {}
        try:
            orders = loader(position["position_id"])
        except Exception:
            return {}
        for order in orders or []:
            raw_order = order.get("raw_response")
            if not isinstance(raw_order, dict):
                continue
            try:
                filled = float(order.get("filled_qty") or 0.0)
            except (TypeError, ValueError):
                continue
            exit_price = order_reference_price(raw_order)
            if filled <= 1e-12 or exit_price is None:
                continue
            if not self._record_pnl_event(
                current_position, str(order.get("exchange_order_id") or ""),
                float(exit_price), filled, raw_order, include_entry_fee=True,
            ):
                return {}
            try:
                self._event(position["position_id"], "CLOSE_ORDER_FILL_BACKFILLED", {
                    "reason": reason, "exit_price": float(exit_price),
                    "closed_quantity": filled,
                    "close_order_id": str(order.get("exchange_order_id") or ""),
                })
            except Exception:
                pass
            return self._finalize_pnl(
                current_position, float(exit_price), filled, raw_order, reason, 0.0,
                fill_verified=True,
            )
        return {}

    def _backfill_stop_fill_pnl(self, position: dict, current_position: dict, reason: str) -> dict:
        """Recover exit PnL when the protective stop itself closed the position.

        Reconcile flips a position to EMERGENCY_EXIT on the quantity drift the
        venue stop fill creates, before anyone observes the fill. The stop
        order read-back still carries the real fill (quantity + average price),
        so the close can be recorded with exchange-verified PnL instead of the
        blanket INCOMPLETE that used to hide every stop-out.
        """
        stop_id = position.get("exchange_stop_order_id")
        if not stop_id:
            return {}
        try:
            stop_order = self.protection_adapter.fetch_stop_order(str(stop_id), position["symbol"])
        except Exception:
            return {}
        filled = float(getattr(stop_order, "filled_quantity", 0.0) or 0.0)
        exit_price = getattr(stop_order, "average_price", None)
        if filled <= 1e-12 or exit_price is None:
            return {}
        raw_order = {"id": getattr(stop_order, "order_id", stop_id), "filled": filled, "average": float(exit_price)}
        # The normalized stop payload carries no fee; the venue order does, and
        # without it the close could never be VERIFIED. Keep the stop fill as
        # the fallback so an unavailable re-fetch still records the exit.
        fetch_order = getattr(self.order_adapter, "fetch_order", None)
        if callable(fetch_order):
            try:
                venue_order = fetch_order(str(raw_order["id"]), position["symbol"], filled)
                raw_filled = float(venue_order.filled_quantity or 0.0)
                raw_price = venue_order.average_price
                if raw_filled > 1e-12 and raw_price is not None:
                    raw_order = {
                        "id": venue_order.order_id or str(raw_order["id"]),
                        "filled": raw_filled, "average": float(raw_price),
                    }
                    if isinstance(venue_order.raw_response, dict) and venue_order.raw_response.get("fee"):
                        raw_order["fee"] = venue_order.raw_response["fee"]
            except Exception:
                pass
        tracked = float(current_position.get("quantity") or 0.0)
        close_qty = min(filled, tracked) if tracked > 1e-12 else filled
        if not self._record_pnl_event(
            current_position, str(raw_order["id"]), float(exit_price),
            close_qty, raw_order, include_entry_fee=True,
        ):
            return {}
        try:
            self._event(position["position_id"], "PROTECTIVE_STOP_FILL_BACKFILLED", {
                "reason": reason, "exit_price": float(exit_price), "closed_quantity": close_qty,
                "stop_order_id": str(raw_order["id"]),
            })
        except Exception:
            pass
        return self._finalize_pnl(
            current_position, float(exit_price), close_qty, raw_order, reason, 0.0,
            fill_verified=True,
        )

    def manual_close(self, position_id: str) -> ExitExecutionResult:
        """Close an open position on operator request (Telegram).

        Protected positions reuse the same verified full-exit path as TP2/stop
        exits: cancel the protective stop, close at market, record the orders
        and PnL, then release the risk reservation. Unprotected fills go
        through the emergency path so the operator is told (via the halt) that
        protection was never verified. Unknown states are refused, never
        guessed.
        """
        position = self.position_manager._load_position(position_id)
        current_state = PositionState(position["status"])
        quantity = float(position.get("quantity") or 0.0)
        if quantity <= 0:
            return ExitExecutionResult(
                position_id, ExitAction.MANUAL_CLOSE.value, current_state.value,
                "position_has_no_quantity",
            )
        if current_state in (
            PositionState.PROTECTED, PositionState.PARTIAL_EXIT, PositionState.TRAILING,
        ):
            decision = ExitDecision(
                ExitAction.MANUAL_CLOSE, quantity=quantity,
                reason="MANUAL_CLOSE_TELEGRAM",
            )
            return full_exit(self, position_id, decision, current_state)
        if current_state == PositionState.EMERGENCY_EXIT:
            return self.retry_emergency_exit(position_id)
        if current_state in (
            PositionState.POSITION_OPEN, PositionState.PROTECTION_PENDING,
        ):
            return self._emergency_close(
                position, quantity, "manual_close_unprotected_position"
            )
        return ExitExecutionResult(
            position_id, ExitAction.MANUAL_CLOSE.value, current_state.value,
            "position_not_closeable",
        )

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
            return process_update_dispatch(
                self, position_id, current_price, regime, atr_1h,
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
