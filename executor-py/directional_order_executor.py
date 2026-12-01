"""Single-leg directional entry, protection, and emergency-close orchestration."""

from dataclasses import dataclass
import time
import uuid
from typing import Any, Optional

from ccxt_directional_order_adapter import NormalizedEntryOrder
from directional_lifecycle import PositionState
from directional_protection import ProtectionAdapter, ProtectionResult
from directional_regime import DirectionalAction


@dataclass(frozen=True)
class DirectionalExecutionResult:
    position_id: str
    status: str
    reason: str
    filled_quantity: float = 0.0
    entry_order_id: Optional[str] = None
    protection: Optional[ProtectionResult] = None
    close_verified: bool = False


class DirectionalOrderExecutor:
    TERMINAL_ORDER_STATES = {"closed", "canceled", "cancelled", "expired", "rejected"}

    def __init__(
        self,
        db_store: Any,
        position_manager: Any,
        risk_manager: Any,
        order_adapter: Any,
        protection_adapter: ProtectionAdapter,
        redis_client: Any,
        clock_ms=None,
    ):
        self.db_store = db_store
        self.position_manager = position_manager
        self.risk_manager = risk_manager
        self.order_adapter = order_adapter
        self.protection_adapter = protection_adapter
        self.redis = redis_client
        self.clock_ms = clock_ms or (lambda: int(time.time() * 1000))

    def _halt(self, reason: str) -> None:
        current = self.redis.get("core:kill_switch_reason")
        if isinstance(current, bytes):
            current = current.decode("utf-8")
        if not current or str(current).startswith("auto:directional_execution:"):
            self.redis.set("core:kill_switch_reason", f"auto:directional_execution:{reason}")
        self.redis.set("core:kill_switch", "true")

    def _record_order(
        self, position_id: str, exchange: str, order: NormalizedEntryOrder,
        role: str, reduce_only: bool = False,
    ) -> bool:
        return self.db_store.upsert_directional_order({
            "position_id": position_id,
            "exchange": exchange,
            "exchange_order_id": order.order_id,
            "client_order_id": order.client_order_id or None,
            "order_role": role,
            "side": order.side,
            "order_type": order.order_type,
            "requested_qty": order.requested_quantity,
            "filled_qty": order.filled_quantity,
            "reduce_only": reduce_only,
            "trigger_price": None,
            "status": order.status,
            "raw_response": order.raw_response,
        })

    def _record_close_order(
        self, position_id: str, exchange: str, symbol: str, side: str,
        requested_qty: float, order: dict,
    ) -> bool:
        if not isinstance(order, dict) or not order.get("id"):
            return False
        return self.db_store.upsert_directional_order({
            "position_id": position_id,
            "exchange": exchange,
            "exchange_order_id": str(order["id"]),
            "client_order_id": order.get("clientOrderId"),
            "order_role": "EMERGENCY_EXIT",
            "side": side,
            "order_type": str(order.get("type") or "market"),
            "requested_qty": requested_qty,
            "filled_qty": float(order.get("filled") or 0.0),
            "reduce_only": self.order_adapter.market_type == "linear_perpetual",
            "trigger_price": None,
            "status": str(order.get("status") or "unknown"),
            "raw_response": order,
        })

    def _mark_emergency(self, position_id: str, reason: str) -> DirectionalExecutionResult:
        try:
            self.position_manager.transition(
                position_id, PositionState.EMERGENCY_EXIT, {"reason": reason}
            )
        finally:
            self._halt(reason)
        return DirectionalExecutionResult(position_id, "EMERGENCY_EXIT", reason)

    def execute(
        self,
        signal: Any,
        exchange: str,
        symbol: str,
        quantity: float,
        group_budget_usdt: float,
        risk_amount_usdt: float,
        notional_usdt: float,
        execution_plan: Any,
        parent_position_id: Optional[str] = None,
        price_tolerance: float = 0.0,
    ) -> DirectionalExecutionResult:
        if signal.action == DirectionalAction.SPOT_LONG:
            strategy_type, position_side, order_side, market_type = "SPOT_LONG", "LONG", "buy", "spot"
        elif signal.action == DirectionalAction.FUTURES_SHORT:
            strategy_type, position_side, order_side, market_type = "FUTURES_SHORT", "SHORT", "sell", "linear_perpetual"
        else:
            raise ValueError("directional signal action does not authorize an entry")
        if self.order_adapter.market_type != market_type:
            raise ValueError("order adapter market type does not match directional action")
        if not execution_plan.accepted or execution_plan.side != order_side.upper():
            raise ValueError("execution plan is not accepted for the requested directional side")
        if quantity <= 0 or risk_amount_usdt <= 0 or notional_usdt <= 0 or group_budget_usdt <= 0:
            raise ValueError("directional quantity and risk/allocation values must be > 0")

        position_id = str(uuid.uuid4())
        risk_group_id = position_id
        if parent_position_id:
            parent = self.position_manager._load_position(parent_position_id)
            if (
                parent.get("strategy_type") != "SPOT_LONG"
                or parent.get("status") not in (
                    PositionState.PROTECTED.value,
                    PositionState.PARTIAL_EXIT.value,
                    PositionState.TRAILING.value,
                )
                or strategy_type != "FUTURES_SHORT"
                or abs(float(parent.get("risk_budget_usdt") or 0) - group_budget_usdt) > 1e-9
            ):
                raise ValueError("hedge child requires a protected Spot LONG parent and the same group budget")
            risk_group_id = str(parent["risk_group_id"])

        position = {
            "position_id": position_id,
            "parent_position_id": parent_position_id,
            "risk_group_id": risk_group_id,
            "strategy_type": strategy_type,
            "exchange": exchange,
            "market_type": market_type,
            "symbol": symbol,
            "side": position_side,
            "status": PositionState.RISK_APPROVED.value,
            "initial_sl": signal.initial_stop,
            "current_sl": signal.initial_stop,
            "tp1_price": signal.targets.tp1,
            "tp2_price": signal.targets.tp2,
            "atr_1h_snapshot": signal.atr_1h_snapshot,
            "regime_4h_snapshot": {"regime": signal.regime.value},
            "risk_budget_usdt": group_budget_usdt,
            "reserved_risk_usdt": risk_amount_usdt,
            "quantity": 0,
            "notional_usdt": 0,
        }
        self.position_manager.create_position(position)

        if not self.position_manager.reserve_and_start_entry(
            position_id, self.risk_manager, group_budget_usdt,
            risk_amount_usdt, notional_usdt,
        ):
            self.position_manager.transition(
                position_id, PositionState.CANCELLED,
                {"reason": "risk_or_allocation_budget_unavailable"},
            )
            return DirectionalExecutionResult(
                position_id, "CANCELLED", "risk_or_allocation_budget_unavailable"
            )

        client_order_id = f"dir-{uuid.uuid4().hex[:24]}"
        try:
            order = self.order_adapter.place_entry(
                symbol, order_side, quantity, execution_plan, client_order_id
            )
        except Exception as exc:
            return self._mark_emergency(position_id, f"entry_submission_uncertain:{exc}")
        if not order.order_id:
            return self._mark_emergency(position_id, "entry_order_id_missing")
        if not self._record_order(position_id, exchange, order, "ENTRY"):
            return self._mark_emergency(position_id, "entry_order_persistence_failed")

        if order.status not in self.TERMINAL_ORDER_STATES:
            try:
                self.order_adapter.cancel_entry(order.order_id, symbol)
                order = self.order_adapter.fetch_order(order.order_id, symbol, quantity)
            except Exception as exc:
                return self._mark_emergency(position_id, f"entry_cancel_or_refresh_uncertain:{exc}")
            if order.status not in self.TERMINAL_ORDER_STATES:
                self._record_order(position_id, exchange, order, "ENTRY")
                return self._mark_emergency(position_id, "entry_order_remains_open_after_cancel")

        if not self._record_order(position_id, exchange, order, "ENTRY"):
            return self._mark_emergency(position_id, "final_entry_order_persistence_failed")
        filled = float(order.filled_quantity)
        if not filled > 0:
            self.position_manager.cancel_position(
                position_id, self.risk_manager, {"reason": "entry_not_filled"}
            )
            return DirectionalExecutionResult(
                position_id, "CANCELLED", "entry_not_filled",
                entry_order_id=order.order_id,
            )
        if filled > quantity + 1e-9 or order.average_price is None:
            return self._mark_emergency(position_id, "entry_overfill_or_average_price_unavailable")

        average = float(order.average_price)
        if not self.db_store.update_directional_position(position_id, {
            "entry_price": average,
            "quantity": filled,
            "notional_usdt": filled * average,
            "opened_at_ms": self.clock_ms(),
        }):
            return self._mark_emergency(position_id, "entry_fill_persistence_failed")
        self.position_manager.transition(
            position_id, PositionState.POSITION_OPEN,
            {"filled_quantity": filled, "average_price": average},
        )
        self.position_manager.transition(
            position_id, PositionState.PROTECTION_PENDING,
            {"stop_price": signal.initial_stop},
        )
        protection = self.position_manager.protect_position(
            position_id, self.protection_adapter, filled,
            signal.initial_stop, f"{client_order_id}-sl", price_tolerance,
        )
        if protection.protected:
            return DirectionalExecutionResult(
                position_id, "PROTECTED", "entry_and_exchange_stop_verified",
                filled, order.order_id, protection,
            )

        try:
            close_order, flat = self.order_adapter.close_position(symbol, position_side, filled)
        except Exception as exc:
            self._halt(f"emergency_close_uncertain:{exc}")
            return DirectionalExecutionResult(
                position_id, "EMERGENCY_EXIT", "protection_failed_and_close_uncertain",
                filled, order.order_id, protection, False,
            )
        close_side = "sell" if position_side == "LONG" else "buy"
        close_recorded = self._record_close_order(
            position_id, exchange, symbol, close_side, filled, close_order
        )
        if flat and close_recorded:
            self.position_manager.close_position(
                position_id, self.risk_manager,
                {"exit_reason": "protective_stop_verification_failed"},
            )
            return DirectionalExecutionResult(
                position_id, "CLOSED", "emergency_close_verified_after_protection_failure",
                filled, order.order_id, protection, True,
            )
        self._halt("emergency_close_not_verified_or_not_persisted")
        return DirectionalExecutionResult(
            position_id, "EMERGENCY_EXIT", "emergency_close_not_verified_or_not_persisted",
            filled, order.order_id, protection, False,
        )
