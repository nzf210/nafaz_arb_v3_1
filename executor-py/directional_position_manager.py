"""Durable directional position lifecycle and protection gate."""

import math
import time
from typing import Any, Dict, List, Optional

from directional_lifecycle import PositionState, transition_position
from directional_pnl_accounting import guard_pnl_downgrade
from directional_protection import (
    ProtectionAdapter, ProtectionResult, place_and_verify_protective_stop,
)

# OKX answers a reduceOnly stop with sCode 51205 until the entry fill is
# visible as a position. Nothing is created on that rejection, so a short
# retry is safe. Live 2026-12-15: a TQQQ entry was emergency-closed one second
# after the fill for exactly this race.
OKX_REDUCE_ONLY_RACE_CODE = "51205"
# Live 2026-12-15: OKX kept answering 51205 for the full 3x1s retry window;
# the entry was emergency-closed for pure fee churn. The rejection places
# nothing, so a longer in-process wait is safe.
PROTECTION_RETRY_ATTEMPTS = 6
PROTECTION_RETRY_DELAY_SECONDS = 2.0


class DirectionalPositionManager:
    def __init__(self, db_store: Any):
        self.db_store = db_store

    def create_position(self, position: Dict[str, Any]) -> str:
        required = (
            "position_id", "risk_group_id", "strategy_type", "exchange",
            "market_type", "symbol", "side", "status", "risk_budget_usdt",
        )
        missing = [field for field in required if field not in position]
        if missing:
            raise ValueError(f"missing directional position fields: {', '.join(missing)}")
        strategy = str(position["strategy_type"])
        side = str(position["side"]).upper()
        if strategy == "SPOT_LONG" and side != "LONG":
            raise ValueError("SPOT_LONG positions must have side LONG")
        if strategy == "FUTURES_SHORT" and side != "SHORT":
            raise ValueError("FUTURES_SHORT positions must have side SHORT")
        parent_id = position.get("parent_position_id")
        if parent_id:
            parent = self._load_position(str(parent_id))
            if (
                parent.get("strategy_type") != "SPOT_LONG"
                or strategy != "FUTURES_SHORT"
                or str(parent.get("risk_group_id")) != str(position["risk_group_id"])
            ):
                raise ValueError("hedge child must be FUTURES_SHORT and share its SPOT_LONG parent's risk group")
        elif str(position["risk_group_id"]) != str(position["position_id"]):
            raise ValueError("standalone directional positions must own their risk group")
        if not self.db_store.create_directional_position(position):
            raise RuntimeError("directional position could not be persisted")
        if not self.db_store.record_directional_event(
            position["position_id"], "POSITION_CREATED",
            {"status": position["status"], "strategy_type": position["strategy_type"]},
        ):
            raise RuntimeError("directional position creation event could not be persisted")
        return str(position["position_id"])

    def _load_position(self, position_id: str, include_closed: bool = False) -> Dict[str, Any]:
        if include_closed:
            loader = getattr(self.db_store, "load_directional_position", None)
            if callable(loader):
                position = loader(position_id)
                if position is not None:
                    return position
        for position in self.db_store.load_open_directional_positions():
            if str(position.get("position_id")) == str(position_id):
                return position
        raise KeyError(f"open directional position not found: {position_id}")

    def transition(
        self, position_id: str, target: PositionState, payload: Optional[Dict[str, Any]] = None
    ) -> PositionState:
        position = self._load_position(position_id)
        current = PositionState(position["status"])
        next_state = transition_position(current, target)
        data = dict(payload or {})
        updates: Dict[str, Any] = {"status": next_state.value}
        # Close metadata often only lives in the transition payload (close
        # callers passed exit_reason there while only status was persisted).
        if data.get("exit_reason") is not None:
            updates["exit_reason"] = data["exit_reason"]
        elif next_state == PositionState.CLOSED and data.get("reason") is not None:
            updates["exit_reason"] = data["reason"]
        if data.get("closed_at_ms") is not None:
            updates["closed_at_ms"] = int(data["closed_at_ms"])
        elif next_state == PositionState.CLOSED:
            updates["closed_at_ms"] = position.get("closed_at_ms") or int(time.time() * 1000)
        if data.get("pnl_status") is not None:
            updates["pnl_status"] = data["pnl_status"]
        if data.get("exit_price") is not None:
            updates["last_exit_price"] = data["exit_price"]
        updates = guard_pnl_downgrade(position, updates)
        if not self.db_store.update_directional_position(position_id, updates):
            raise RuntimeError("directional position state update failed")
        event_payload = {"from": current.value, "to": next_state.value, **data}
        if not self.db_store.record_directional_event(
            position_id, "STATE_TRANSITION", event_payload
        ):
            raise RuntimeError("directional state transition event failed")
        return next_state

    def reserve_and_start_entry(
        self,
        position_id: str,
        risk_manager: Any,
        group_budget_usdt: float,
        risk_amount_usdt: float,
        notional_usdt: float,
    ) -> bool:
        position = self._load_position(position_id)
        if PositionState(position["status"]) != PositionState.RISK_APPROVED:
            raise ValueError("risk reservation requires RISK_APPROVED position state")
        reserved = risk_manager.reserve_position(
            position_id=position_id,
            risk_group_id=str(position["risk_group_id"]),
            group_budget_usdt=group_budget_usdt,
            risk_amount_usdt=risk_amount_usdt,
            notional_usdt=notional_usdt,
        )
        if not reserved:
            return False
        try:
            self.transition(
                position_id, PositionState.ENTRY_PENDING,
                {"risk_reserved_usdt": risk_amount_usdt, "notional_reserved_usdt": notional_usdt},
            )
        except Exception:
            # Releasing on a failed state transition is safe because no entry order was sent.
            risk_manager.release_position(position_id)
            raise
        return True

    def cancel_position(
        self,
        position_id: str,
        risk_manager: Any,
        payload: Optional[Dict[str, Any]] = None,
    ) -> PositionState:
        position = self._load_position(position_id)
        current = PositionState(position["status"])
        if current not in (PositionState.RISK_APPROVED, PositionState.ENTRY_PENDING):
            raise ValueError("only pre-fill or cancelled-entry positions can be cancelled")
        cancelled = self.transition(position_id, PositionState.CANCELLED, payload)
        if not risk_manager.release_position(position_id):
            raise RuntimeError("cancelled position risk/allocation reservation could not be released")
        return cancelled

    def close_position(
        self,
        position_id: str,
        risk_manager: Any,
        payload: Optional[Dict[str, Any]] = None,
    ) -> PositionState:
        position = self._load_position(position_id)
        current = PositionState(position["status"])
        if current not in (PositionState.EXIT_PENDING, PositionState.EMERGENCY_EXIT):
            raise ValueError("position must be exiting before it can be closed")
        close_payload = dict(payload or {})
        if not close_payload.get("exit_reason"):
            close_payload["exit_reason"] = (
                close_payload.get("reason")
                or position.get("exit_reason")
                or "unspecified_close"
            )
        if close_payload.get("closed_at_ms") is None:
            close_payload["closed_at_ms"] = (
                position.get("closed_at_ms") or int(time.time() * 1000)
            )
        closed = self.transition(position_id, PositionState.CLOSED, close_payload)
        if not risk_manager.release_position(position_id):
            raise RuntimeError("closed position risk/allocation reservation could not be released")
        return closed

    def protect_position(
        self,
        position_id: str,
        adapter: ProtectionAdapter,
        quantity: float,
        stop_price: float,
        client_order_id: str,
        price_tolerance: float = 0.0,
    ) -> ProtectionResult:
        position = self._load_position(position_id)
        if PositionState(position["status"]) != PositionState.PROTECTION_PENDING:
            raise ValueError("position must be in PROTECTION_PENDING before stop placement")
        result = None
        visible_contracts = None
        effective_quantity = quantity
        quantizer = getattr(adapter, "quantize_quantity", None)
        if callable(quantizer):
            effective_quantity = float(quantizer(position["symbol"], quantity))
            if not math.isfinite(effective_quantity) or effective_quantity <= 0:
                return ProtectionResult(
                    False, None, "protective_order_quantity_insufficient",
                    f"requested={quantity}, quantized={effective_quantity}", True,
                )
        for attempt in range(1, PROTECTION_RETRY_ATTEMPTS + 1):
            result = place_and_verify_protective_stop(
                adapter=adapter,
                symbol=position["symbol"],
                position_side=position["side"],
                quantity=effective_quantity,
                trigger_price=stop_price,
                client_order_id=client_order_id,
                price_tolerance=price_tolerance,
            )
            if result.protected or result.order is not None:
                break
            if (
                attempt < PROTECTION_RETRY_ATTEMPTS
                and OKX_REDUCE_ONLY_RACE_CODE in str(result.error or "")
            ):
                time.sleep(PROTECTION_RETRY_DELAY_SECONDS)
                visibility = getattr(adapter, "position_contracts", None)
                if callable(visibility):
                    try:
                        visible_contracts = float(visibility(position["symbol"]))
                    except Exception:
                        visible_contracts = None
                continue
            break
        if not result.protected and OKX_REDUCE_ONLY_RACE_CODE in str(result.error or ""):
            result = ProtectionResult(
                result.protected, result.order, result.reason,
                error=(
                    f"{result.error} attempts={PROTECTION_RETRY_ATTEMPTS} "
                    f"position_contracts={visible_contracts}"
                ),
                emergency_exit_required=result.emergency_exit_required,
            )
        if result.order is not None:
            order = result.order
            if not self.db_store.upsert_directional_order({
                "position_id": position_id,
                "exchange": position["exchange"],
                "exchange_order_id": order.order_id,
                "client_order_id": client_order_id,
                "order_role": "STOP_LOSS",
                "side": order.side,
                "order_type": order.order_type,
                "requested_qty": quantity,
                "filled_qty": 0,
                "reduce_only": order.reduce_only,
                "trigger_price": order.trigger_price,
                "status": order.status,
                "raw_response": {
                    "verified": result.protected,
                    "verification_reason": result.reason,
                },
            }):
                canceled = False
                try:
                    canceled = bool(adapter.cancel_stop_order(order.order_id, position["symbol"]))
                except Exception:
                    canceled = False
                if not canceled:
                    raise RuntimeError(
                        "protective order record persistence failed and stop cancellation is unverified"
                    )
                raise RuntimeError(
                    "protective order record could not be persisted; unrecorded stop was canceled"
                )
        if result.protected:
            target = PositionState.PROTECTED
            updates = {
                "status": target.value,
                "protection_status": "VERIFIED",
                "exchange_stop_order_id": result.order.order_id,
            }
            event_type = "PROTECTION_VERIFIED"
        else:
            target = PositionState.EMERGENCY_EXIT
            updates = {
                "status": target.value,
                "protection_status": "FAILED",
            }
            event_type = "PROTECTION_FAILED"
        if not self.db_store.update_directional_position(position_id, updates):
            raise RuntimeError("directional protection state update failed")
        if not self.db_store.record_directional_event(
            position_id, event_type,
            {"reason": result.reason, "error": result.error, "emergency_exit_required": result.emergency_exit_required},
        ):
            raise RuntimeError("directional protection event could not be persisted")
        return result

    def unprotected_open_positions(self) -> List[Dict[str, Any]]:
        positions = self.db_store.load_open_directional_positions()
        pre_entry = {
            PositionState.SCANNING.value,
            PositionState.SIGNAL_VALIDATED.value,
            PositionState.RISK_APPROVED.value,
            PositionState.CLOSED.value,
            PositionState.CANCELLED.value,
        }
        return [
            position for position in positions
            if position.get("status") not in pre_entry
            and position.get("protection_status") != "VERIFIED"
        ]
