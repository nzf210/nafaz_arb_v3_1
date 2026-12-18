"""Paper-only handoff from an evaluated/sized signal into the production lifecycle managers.

This module deliberately accepts a pre-evaluated signal and an execution plan. It
does not construct market-data, risk-snapshot, CCXT, or live execution clients.
"""
import math
from typing import Any, Dict

from directional_exit_manager import DirectionalExitManager
from directional_lifecycle import PositionState
from directional_position_manager import DirectionalPositionManager


class PaperDirectionalOrchestrator:
    """Open and manage one paper market using production lifecycle managers."""

    def __init__(
        self,
        runtime: Any,
        db_store: Any,
        risk_manager: Any,
        redis_client: Any,
        market_type: str,
        *,
        stop_buffer_atr: float,
        quantity_step: float,
        minimum_quantity: float,
        tp1_fraction: float = 0.5,
        price_tolerance: float = 0.0,
        clock_ms=None,
    ):
        if market_type not in ("spot", "linear_perpetual"):
            raise ValueError("paper orchestrator market_type is unsupported")
        self.runtime = runtime
        self.db_store = db_store
        self.risk_manager = risk_manager
        # Lightweight test doubles may mirror the production store-backed risk
        # coordinator. Production DirectionalRiskManager already owns db_store.
        if getattr(self.risk_manager, "db_store", None) is None:
            try:
                self.risk_manager.db_store = db_store
            except Exception:
                pass
        self.market_type = market_type
        self.exchange = "paper"
        self.order_adapter = runtime.order_adapter(market_type)
        self.protection_adapter = runtime.protection_adapter(market_type)
        # Identity checks prevent accidental injection of a live adapter.
        if getattr(self.order_adapter, "broker", None) is not runtime.broker:
            raise ValueError("paper order adapter is not owned by the supplied runtime")
        if getattr(self.protection_adapter, "broker", None) is not runtime.broker:
            raise ValueError("paper protection adapter is not owned by the supplied runtime")
        self.position_manager = DirectionalPositionManager(db_store)
        self.exit_manager = DirectionalExitManager(
            db_store, self.position_manager, risk_manager,
            self.order_adapter, self.protection_adapter, redis_client,
            stop_buffer_atr=stop_buffer_atr,
            quantity_step=quantity_step,
            minimum_quantity=minimum_quantity,
            tp1_fraction=tp1_fraction,
            price_tolerance=price_tolerance,
            clock_ms=clock_ms,
        )

    @staticmethod
    def _finite_positive(value: Any, field: str) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{field} must be a finite positive number")
        result = float(value)
        if not math.isfinite(result) or result <= 0:
            raise ValueError(f"{field} must be a finite positive number")
        return result

    def open_from_signal(
        self,
        position: Dict[str, Any],
        *,
        quantity: float,
        execution_plan: Any,
        group_budget_usdt: float,
        risk_amount_usdt: float,
        notional_usdt: float,
        client_order_id: str,
    ) -> Dict[str, Any]:
        """Persist, reserve, paper-fill, and protect an already-sized signal.

        position must include the strategy's entry/exit levels (entry_price,
        current_sl, tp1_price, tp2_price) and the required lifecycle identity.
        A deterministic position_id/client_order_id should be derived upstream
        from the signal identity to make caller retries recognizable.
        """
        if not isinstance(position, dict):
            raise ValueError("position must be a dictionary")
        if position.get("exchange") not in (None, "paper"):
            raise ValueError("paper orchestrator refuses non-paper exchanges")
        if position.get("market_type") != self.market_type:
            raise ValueError("position market_type does not match paper orchestrator")
        strategy = position.get("strategy_type")
        expected = {
            ("spot", "SPOT_LONG"): ("LONG", "buy"),
            ("linear_perpetual", "FUTURES_SHORT"): ("SHORT", "sell"),
        }
        spec = expected.get((self.market_type, strategy))
        if spec is None or str(position.get("side", "")).upper() != spec[0]:
            raise ValueError("position strategy/side does not match paper market")
        quantity = self._finite_positive(quantity, "quantity")
        group_budget_usdt = self._finite_positive(group_budget_usdt, "group_budget_usdt")
        risk_amount_usdt = self._finite_positive(risk_amount_usdt, "risk_amount_usdt")
        notional_usdt = self._finite_positive(notional_usdt, "notional_usdt")
        if not client_order_id or not getattr(execution_plan, "accepted", False):
            raise ValueError("accepted execution plan and client_order_id are required")
        if str(getattr(execution_plan, "side", "")).upper() != spec[1].upper():
            raise ValueError("execution plan side does not match paper strategy")

        record = dict(position)
        record.update({
            "exchange": "paper",
            "market_type": self.market_type,
            "status": PositionState.SCANNING.value,
            "quantity": quantity,
        })
        position_id = str(record.get("position_id") or "")
        if not position_id:
            raise ValueError("position_id is required")
        if strategy == "SPOT_LONG":
            baseline = self.runtime.capture_spot_baseline(record["symbol"])
            record["pre_entry_base_balance"] = baseline
        else:
            record.setdefault("pre_entry_base_balance", None)

        self.position_manager.create_position(record)
        self.position_manager.transition(position_id, PositionState.SIGNAL_VALIDATED)
        self.position_manager.transition(position_id, PositionState.RISK_APPROVED)
        if not self.position_manager.reserve_and_start_entry(
            position_id, self.risk_manager, group_budget_usdt,
            risk_amount_usdt, notional_usdt,
        ):
            self.position_manager.cancel_position(
                position_id, self.risk_manager, {"reason": "paper_risk_reservation_rejected"}
            )
            return {"position_id": position_id, "status": PositionState.CANCELLED.value}

        order = self.runtime.submit_entry(
            self.market_type, record["symbol"], spec[1], quantity,
            execution_plan, client_order_id,
        )
        if order.status == "open":
            order = self.runtime.cancel_entry(
                self.market_type, order.order_id, record["symbol"]
            )

        filled = float(order.filled_quantity)
        if not math.isfinite(filled) or filled < 0 or filled > quantity + 1e-9:
            self.position_manager.transition(
                position_id, PositionState.EMERGENCY_EXIT,
                {"reason": "paper_entry_fill_quantity_invalid"},
            )
            emergency = self.exit_manager.retry_emergency_exit(position_id)
            return {"position_id": position_id, "status": emergency.status, "emergency_exit": emergency}

        if filled <= 0:
            persisted = self.db_store.upsert_directional_order({
                "position_id": position_id,
                "exchange": "paper",
                "exchange_order_id": order.order_id,
                "client_order_id": client_order_id,
                "order_role": "ENTRY",
                "side": order.side,
                "order_type": order.order_type,
                "requested_qty": quantity,
                "filled_qty": 0.0,
                "reduce_only": False,
                "trigger_price": None,
                "status": order.status,
                "raw_response": order.raw_response,
            })
            if not persisted:
                self.position_manager.transition(
                    position_id, PositionState.EMERGENCY_EXIT,
                    {"reason": "paper_unfilled_entry_order_persistence_failed"},
                )
                return {"position_id": position_id, "status": PositionState.EMERGENCY_EXIT.value}
            self.position_manager.cancel_position(
                position_id, self.risk_manager, {"reason": "paper_entry_not_filled"}
            )
            return {"position_id": position_id, "status": PositionState.CANCELLED.value, "order": order}

        # Persist exposure before order bookkeeping so a bookkeeping failure can
        # still be recovered by the emergency-close path using the known quantity.
        entry_price = order.average_price
        updates = {
            "quantity": filled,
            "protection_status": "PENDING",
            "notional_usdt": filled * float(entry_price) if entry_price is not None else 0.0,
        }
        if entry_price is not None:
            if not math.isfinite(float(entry_price)) or float(entry_price) <= 0:
                entry_price = None
            else:
                updates["entry_price"] = float(entry_price)
        if not self.db_store.update_directional_position(position_id, updates):
            self.position_manager.transition(
                position_id, PositionState.EMERGENCY_EXIT,
                {"reason": "paper_entry_fill_state_persistence_failed", "filled_quantity": filled},
            )
            emergency = self.exit_manager.retry_emergency_exit(position_id)
            return {"position_id": position_id, "status": emergency.status, "emergency_exit": emergency}

        self.position_manager.transition(
            position_id, PositionState.POSITION_OPEN,
            {"filled_quantity": filled, "entry_price": entry_price, "order_id": order.order_id},
        )
        persisted = self.db_store.upsert_directional_order({
            "position_id": position_id,
            "exchange": "paper",
            "exchange_order_id": order.order_id,
            "client_order_id": client_order_id,
            "order_role": "ENTRY",
            "side": order.side,
            "order_type": order.order_type,
            "requested_qty": quantity,
            "filled_qty": filled,
            "reduce_only": False,
            "trigger_price": None,
            "status": order.status,
            "raw_response": order.raw_response,
        })
        if not persisted:
            self.position_manager.transition(
                position_id, PositionState.EMERGENCY_EXIT,
                {"reason": "paper_entry_order_persistence_failed"},
            )
            emergency = self.exit_manager.retry_emergency_exit(position_id)
            return {"position_id": position_id, "status": emergency.status, "emergency_exit": emergency}

        if entry_price is None:
            self.position_manager.transition(
                position_id, PositionState.EMERGENCY_EXIT,
                {"reason": "paper_entry_fill_price_unavailable"},
            )
            emergency = self.exit_manager.retry_emergency_exit(position_id)
            return {"position_id": position_id, "status": emergency.status, "emergency_exit": emergency}

        self.position_manager.transition(position_id, PositionState.PROTECTION_PENDING)
        try:
            protection = self.position_manager.protect_position(
                position_id, self.protection_adapter, filled,
                self._finite_positive(record.get("current_sl"), "current_sl"),
                f"paper-stop-{position_id}",
            )
        except Exception as exc:
            current = self.position_manager._load_position(position_id)
            if current["status"] != PositionState.EMERGENCY_EXIT.value:
                self.position_manager.transition(
                    position_id, PositionState.EMERGENCY_EXIT,
                    {"reason": f"paper_protection_exception:{exc}"},
                )
            emergency = self.exit_manager.retry_emergency_exit(position_id)
            return {
                "position_id": position_id,
                "status": emergency.status,
                "emergency_exit": emergency,
            }

        current = self.position_manager._load_position(position_id)
        emergency = None
        if current["status"] == PositionState.EMERGENCY_EXIT.value:
            emergency = self.exit_manager.retry_emergency_exit(position_id)
            current = self.position_manager._load_position(position_id) if emergency.status != "CLOSED" else {
                "status": PositionState.CLOSED.value
            }
        return {
            "position_id": position_id,
            "status": current["status"],
            "filled_quantity": filled,
            "entry_price": float(entry_price),
            "entry_order_id": order.order_id,
            "protection": protection,
            "emergency_exit": emergency,
        }

    def recover(self) -> Dict[str, Any]:
        """Restore the paper broker and fail closed on DB/broker lifecycle drift.

        The broker ledger and directional position store are separate durable
        domains. Recovery therefore validates their agreement; it never guesses
        missing fills, recreates orders, or silently repairs exposure.
        """
        runtime_report = self.runtime.recover()
        issues = list(runtime_report.get("issues", []))
        if not runtime_report.get("ready", False):
            self.exit_manager._halt("paper_runtime_recovery_failed")

        open_positions = [
            item for item in self.db_store.load_open_directional_positions()
            if item.get("market_type") == self.market_type
            and item.get("exchange") == "paper"
        ]
        # Risk and allocation reservations live in separate durable tables
        # from position rows. Audit the complete account-wide set so a paper
        # restart cannot silently retain orphaned budget or resume without it.
        reservation_reader = getattr(
            self.db_store, "directional_active_budget_reservations", None
        )
        if not callable(reservation_reader):
            issues.append({
                "type": "RISK_RESERVATION_AUDIT_UNAVAILABLE",
                "reason": "durable active risk reservation audit is unavailable",
            })
        else:
            try:
                reservation_report = reservation_reader()
                reservations = reservation_report.get("reservations", {})
                incomplete = reservation_report.get("incomplete_position_ids", [])
                all_open = self.db_store.load_open_directional_positions()
                reserved_states = {
                    PositionState.ENTRY_PENDING.value,
                    PositionState.POSITION_OPEN.value,
                    PositionState.PROTECTION_PENDING.value,
                    PositionState.PROTECTED.value,
                    PositionState.PARTIAL_EXIT.value,
                    PositionState.TRAILING.value,
                    PositionState.EXIT_PENDING.value,
                    PositionState.EMERGENCY_EXIT.value,
                }
                expected_ids = {
                    str(item.get("position_id"))
                    for item in all_open
                    if item.get("status") in reserved_states
                }
                active_ids = set(reservations)
                for position_id in sorted(expected_ids - active_ids):
                    issues.append({
                        "type": "RISK_RESERVATION_MISSING",
                        "position_id": position_id,
                        "reason": "open lifecycle position has no active risk/allocation reservation",
                    })
                for position_id in sorted(active_ids - expected_ids):
                    issues.append({
                        "type": "ORPHAN_RISK_RESERVATION",
                        "position_id": position_id,
                        "reason": "active risk/allocation reservation has no matching open position",
                    })
                for position_id in incomplete:
                    issues.append({
                        "type": "RISK_RESERVATION_INCOMPLETE",
                        "position_id": str(position_id),
                        "reason": "risk and allocation reservation tables disagree",
                    })
            except Exception as exc:
                issues.append({
                    "type": "RISK_RESERVATION_AUDIT_FAILED",
                    "reason": str(exc),
                })

        seen_exposures = {}
        for position in open_positions:
            position_id = str(position.get("position_id"))
            symbol = str(position.get("symbol") or "")
            side = str(position.get("side") or "").upper()
            status = str(position.get("status") or "")
            quantity = float(position.get("quantity") or 0.0)
            baseline = position.get("pre_entry_base_balance")
            try:
                if self.market_type == "spot" and side == "LONG":
                    if baseline is None:
                        raise ValueError("Spot position has no persisted pre-entry baseline")
                    exposure = max(0.0, self.runtime.spot_balance(symbol) - float(baseline))
                    stop_side = "sell"
                elif self.market_type == "linear_perpetual" and side == "SHORT":
                    exposure = self.runtime.short_quantity(symbol)
                    stop_side = "buy"
                else:
                    raise ValueError("position side is incompatible with paper market")
                seen_exposures[(symbol, side)] = seen_exposures.get((symbol, side), 0.0) + quantity
                if status in (PositionState.CLOSED.value, PositionState.CANCELLED.value):
                    continue
                if not math.isfinite(quantity) or quantity <= 0:
                    raise ValueError("persisted open position quantity is invalid")
                if abs(exposure - quantity) > 1e-8:
                    raise ValueError(
                        f"broker exposure {exposure} does not match DB quantity {quantity}"
                    )
                stop_id = position.get("exchange_stop_order_id")
                protected_states = {
                    PositionState.PROTECTED.value,
                    PositionState.PARTIAL_EXIT.value,
                    PositionState.TRAILING.value,
                }
                if status in protected_states:
                    if not stop_id:
                        raise ValueError("protected position has no persisted stop id")
                    stop = self.runtime.fetch_stop(str(stop_id), symbol)
                    if stop.status.lower() != "open" or stop.side.lower() != stop_side:
                        raise ValueError("persisted protective stop is not active or has wrong side")
                    if abs(float(stop.quantity) - quantity) > 1e-8:
                        raise ValueError("protective stop quantity does not match DB position")
                elif status not in (
                    PositionState.ENTRY_PENDING.value,
                    PositionState.POSITION_OPEN.value,
                    PositionState.PROTECTION_PENDING.value,
                    PositionState.EXIT_PENDING.value,
                    PositionState.EMERGENCY_EXIT.value,
                ):
                    raise ValueError(f"unexpected recoverable lifecycle state: {status}")
                # EXIT_PENDING and EMERGENCY_EXIT are not proof that exposure
                # is safe after a process restart. The broker may have lost the
                # exit request or the exit may have failed before a durable fill.
                # Recovery therefore never resumes with an open, unprotected
                # exposure; an operator must reconcile it explicitly.
                if status not in protected_states:
                    raise ValueError("open exposure is not in a verified protected state")
            except Exception as exc:
                issues.append({
                    "type": "POSITION_RECOVERY_MISMATCH",
                    "position_id": position_id,
                    "symbol": symbol,
                    "reason": str(exc),
                })

        if issues:
            self.exit_manager._halt("paper_position_recovery_mismatch")
        return {
            "ready": not issues,
            "runtime": runtime_report,
            "open_positions_checked": len(open_positions),
            "issues": issues,
            "action": "RESUME" if not issues else "HALT_FOR_MANUAL_RECONCILIATION",
        }

    def process_bar(
        self,
        symbol: str,
        open_: float,
        high: float,
        low: float,
        close: float,
    ):
        """Simulate OHLC protective-stop fills and reconcile them into position state."""
        triggered = self.runtime.process_bar(symbol, open_, high, low, close)
        results = []
        for stop in triggered:
            position = next((
                item for item in self.db_store.load_open_directional_positions()
                if item.get("symbol") == symbol
                and str(item.get("exchange_stop_order_id")) == str(stop.order_id)
            ), None)
            if position is None:
                self.exit_manager._halt("paper_stop_fill_without_matching_position")
                results.append({
                    "order_id": stop.order_id,
                    "status": "UNRECONCILED",
                    "reason": "paper_stop_fill_without_matching_position",
                })
                continue

            position_id = str(position["position_id"])
            order = self.runtime.fetch_order(stop.order_id, symbol)
            order_record = {
                "position_id": position_id,
                "exchange": "paper",
                "exchange_order_id": order.order_id,
                "client_order_id": order.client_order_id,
                "order_role": "STOP_LOSS",
                "side": order.side,
                "order_type": order.order_type,
                "requested_qty": order.requested_quantity,
                "filled_qty": order.filled_quantity,
                "reduce_only": True,
                "trigger_price": stop.trigger_price,
                "status": order.status,
                "raw_response": order.raw_response,
            }
            if not self.db_store.upsert_directional_order(order_record):
                self.position_manager.transition(
                    position_id, PositionState.EMERGENCY_EXIT,
                    {"reason": "paper_stop_fill_order_persistence_failed"},
                )
                recovery = self.exit_manager.retry_emergency_exit(position_id)
                results.append({"position_id": position_id, "status": recovery.status, "recovery": recovery})
                continue

            filled = float(order.filled_quantity)
            expected = float(position.get("quantity") or 0.0)
            if (
                not math.isfinite(filled) or filled <= 0
                or abs(filled - expected) > 1e-9
                or order.average_price is None
            ):
                self.position_manager.transition(
                    position_id, PositionState.EMERGENCY_EXIT,
                    {"reason": "paper_stop_fill_quantity_or_price_mismatch"},
                )
                recovery = self.exit_manager.retry_emergency_exit(position_id)
                results.append({"position_id": position_id, "status": recovery.status, "recovery": recovery})
                continue

            self.position_manager.transition(
                position_id, PositionState.EXIT_PENDING,
                {"reason": "paper_protective_stop_filled", "order_id": order.order_id},
            )
            if not self.exit_manager._record_pnl_event(
                position, order.order_id, float(order.average_price),
                filled, order.raw_response, include_entry_fee=True,
            ):
                self.position_manager.transition(
                    position_id, PositionState.EMERGENCY_EXIT,
                    {"reason": "paper_stop_fill_pnl_event_persistence_failed"},
                )
                recovery = self.exit_manager.retry_emergency_exit(position_id)
                results.append({"position_id": position_id, "status": recovery.status, "recovery": recovery})
                continue

            updates = self.exit_manager._finalize_pnl(
                position, float(order.average_price), filled,
                order.raw_response, "STOP", 0.0,
            )
            updates.update({
                "protection_status": "NOT_REQUIRED",
                "exchange_stop_order_id": None,
            })
            if not self.db_store.update_directional_position(position_id, updates):
                self.position_manager.transition(
                    position_id, PositionState.EMERGENCY_EXIT,
                    {"reason": "paper_stop_fill_position_update_failed"},
                )
                recovery = self.exit_manager.retry_emergency_exit(position_id)
                results.append({"position_id": position_id, "status": recovery.status, "recovery": recovery})
                continue
            self.position_manager.close_position(
                position_id, self.risk_manager,
                {
                    "exit_reason": "STOP", "exit_price": float(order.average_price),
                    "pnl_status": updates.get("pnl_status"),
                    "closed_at_ms": updates.get("closed_at_ms"),
                },
            )
            results.append({
                "position_id": position_id,
                "status": PositionState.CLOSED.value,
                "reason": "paper_protective_stop_filled",
                "filled_quantity": filled,
                "exit_price": float(order.average_price),
                "pnl_status": "INCOMPLETE",
            })
        return tuple(results)

    def process_exit_update(
        self,
        position_id: str,
        current_price: float,
        regime: Any,
        atr_1h: float,
        swing_low_1h=None,
        swing_high_1h=None,
    ):
        """Run the production TP/SL/trailing lifecycle against paper-only adapters."""
        self.runtime.update_mark_price(
            self.position_manager._load_position(position_id)["symbol"],
            self._finite_positive(current_price, "current_price"),
        )
        return self.exit_manager.process_update(
            position_id, current_price, regime, atr_1h,
            swing_low_1h, swing_high_1h,
        )
