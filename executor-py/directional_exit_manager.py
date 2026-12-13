"""Exchange-aware directional TP1, TP2, stop, and trailing lifecycle manager."""

from dataclasses import dataclass
import math
import time
from datetime import datetime, timezone
from typing import Any, Optional

from directional_exit_dispatch import process_update_dispatch
from directional_exit_policy import ExitAction, ExitExecutionResult, evaluate_directional_exit
from directional_fees import extract_fee_usdt, resolve_funding_usdt
from directional_lifecycle import PositionState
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
        """Best available execution price from a CCXT order payload.

        Venues normalize fills inconsistently: some only expose ``average``,
        MEXC keeps the realized price in ``info.dealAvgPrice`` and may leave
        ``average`` unset, and rejected/unsigned payloads only carry the last
        quoted ``price``. Never fabricate a price, but do not discard a
        reported one just because it lives in a venue-specific field.
        """
        if not isinstance(raw_order, dict):
            return None
        info = raw_order.get("info") if isinstance(raw_order.get("info"), dict) else {}
        for candidate in (
            raw_order.get("average"), raw_order.get("avgPrice"),
            info.get("dealAvgPrice"), info.get("avgPrice"),
            raw_order.get("price"), info.get("price"),
        ):
            if candidate in (None, ""):
                continue
            try:
                value = float(candidate)
            except (TypeError, ValueError):
                continue
            if math.isfinite(value) and value > 0:
                return value
        return None

    @staticmethod
    def _pnl_status(
        fee_known: bool, funding_known: bool, price_known: bool, fill_verified: bool,
    ) -> str:
        """VERIFIED only when every PnL input is exchange-confirmed.

        An inferred closed quantity (venue omitted fill details while the
        exchange balance confirmed flat) is recorded as ESTIMATED so the loss
        still reaches the daily ledger, and never as VERIFIED.
        """
        if fee_known and funding_known and price_known:
            return "VERIFIED" if fill_verified else "ESTIMATED"
        return "INCOMPLETE"

    @staticmethod
    def _pnl_incomplete_reason(
        fee_known: bool, funding_known: bool, price_known: bool,
    ) -> str:
        if not price_known:
            return "directional_pnl_exit_price_unverified"
        if not fee_known:
            return "directional_pnl_fee_unverified"
        return "directional_funding_unreconciled"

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
        return resolve_funding_usdt(self.funding_provider, position, closed_at_ms)

    def _record_pnl_event(
        self, position: dict, order_id: str, exit_price: Optional[float],
        quantity: float, raw_order: dict, quantity_inferred: bool = False,
    ) -> bool:
        if not order_id:
            return False
        if exit_price is None:
            exit_price = self._order_reference_price(raw_order)
        fee, fee_known = self._fee_usdt(raw_order)
        gross = self._gross_pnl(position, exit_price, quantity)
        recorder = getattr(self.db_store, "record_directional_pnl_event", None)
        if not callable(recorder):
            return False
        # Never treat absent fees/funding as zero-cost verified PnL. Funding is
        # only known when the provider returns a finite value; otherwise the
        # event is persisted as INCOMPLETE and entries stay halted.
        funding, funding_known = self._resolve_funding(position, self.clock_ms())
        price_known = exit_price is not None
        status = self._pnl_status(
            fee_known, funding_known, price_known, not quantity_inferred
        )
        persisted = bool(recorder(
            position_id=position["position_id"],
            exchange_order_id=str(order_id),
            utc_date=datetime.now(timezone.utc).date(),
            gross_pnl_usdt=gross,
            fee_usdt=fee,
            funding_usdt=funding,
            pnl_status=status,
        ))
        if persisted and status == "INCOMPLETE":
            self._halt(self._pnl_incomplete_reason(fee_known, funding_known, price_known))
        return persisted

    def _finalize_pnl(
        self, position: dict, exit_price: Optional[float], quantity: float,
        raw_order: dict, exit_reason: str, remaining_quantity: float,
        fill_verified: bool = True,
    ) -> dict:
        if exit_price is None:
            exit_price = self._order_reference_price(raw_order)
        fee, fee_known = self._fee_usdt(raw_order)
        closed_at_ms = self.clock_ms()
        funding, funding_known = self._resolve_funding(position, closed_at_ms)
        realized = float(position.get("realized_pnl_usdt") or 0.0)
        realized += self._gross_pnl(position, exit_price, quantity) - fee + funding
        exit_fees = float(position.get("exit_fee_usdt") or 0.0) + fee
        total_funding = float(position.get("funding_usdt") or 0.0) + funding
        fully_closed = remaining_quantity <= 1e-10
        return {
            "realized_pnl_usdt": realized,
            "exit_fee_usdt": exit_fees,
            "funding_usdt": total_funding,
            "last_exit_price": exit_price,
            "pnl_status": self._pnl_status(
                fee_known, funding_known, exit_price is not None, fill_verified
            ),
            "quantity": remaining_quantity,
            "unrealized_pnl_usdt": 0.0 if fully_closed else position.get("unrealized_pnl_usdt"),
            "exit_reason": exit_reason if fully_closed else position.get("exit_reason"),
            "closed_at_ms": closed_at_ms if fully_closed else position.get("closed_at_ms"),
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
