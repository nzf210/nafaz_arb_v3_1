"""Single-leg directional entry, protection, and emergency-close orchestration."""

from dataclasses import dataclass
import logging
import math
import time
import uuid
from typing import Any, Optional

from ccxt_directional_order_adapter import NormalizedEntryOrder
from directional_emergency_close import emergency_close
from directional_feature_snapshot import build_feature_snapshot
from directional_lifecycle import PositionState
from directional_entry_recovery import resolve_unknown_entry
from directional_order_ids import new_client_order_id
from directional_order_records import record_close_order, record_unknown_entry
from directional_order_rejection import finalize_rejected_entry
from directional_rejection import is_definitive_rejection
from directional_entry_fill import await_entry_fill
from directional_fees import extract_fee_usdt
from directional_protection import (
    ProtectionAdapter, ProtectionResult, protection_supported,
)
from directional_regime import DirectionalAction

logger = logging.getLogger(__name__)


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
        entry_fill_wait_seconds: float = 0.0,
        fill_poll_interval_seconds: float = 2.0,
        sleeper=None,
        funding_provider=None,
    ):
        self.db_store = db_store
        self.position_manager = position_manager
        self.risk_manager = risk_manager
        self.order_adapter = order_adapter
        self.protection_adapter = protection_adapter
        self.redis = redis_client
        self.clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        self.entry_fill_wait_seconds = max(0.0, float(entry_fill_wait_seconds))
        self.fill_poll_interval_seconds = max(0.05, float(fill_poll_interval_seconds))
        self._sleep = sleeper or time.sleep
        # Optional callable(position, opened_at_ms, closed_at_ms) -> funding.
        # Without it, futures emergency-close PnL stays INCOMPLETE.
        self.funding_provider = funding_provider

    def _halt(self, reason: str) -> None:
        current = self.redis.get("core:kill_switch_reason")
        if isinstance(current, bytes):
            current = current.decode("utf-8")
        # Only set kill_switch if no auto reason is already active from any component
        # This prevents one component from unconditionally blocking others
        if not current or not str(current).startswith("auto:"):
            self.redis.set("core:kill_switch_reason", f"auto:directional_execution:{reason}")
            self.redis.set("core:kill_switch", "true")

    def _record_order(
        self, position_id: str, exchange: str, order: NormalizedEntryOrder,
        role: str, reduce_only: bool = False,
    ) -> bool:
        try:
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
        except Exception as exc:
            logger.exception(
                "failed to persist directional %s order %s for position %s: %s",
                role, getattr(order, "order_id", None), position_id, exc,
            )
            return False

    def _record_close_order(self, position_id, exchange, symbol, side, requested_qty, order):
        return record_close_order(self, position_id, exchange, symbol, side, requested_qty, order)

    def _record_unknown_entry(self, position_id, exchange, symbol, side, quantity,
                              client_order_id, order_type, error):
        return record_unknown_entry(self, position_id, exchange, symbol, side, quantity,
                                    client_order_id, order_type, error)

    def _capture_feature_snapshot(
        self, *, position_id: str, signal: Any, exchange: str, symbol: str,
        market_type: str, position_side: str, strategy_type: str, quantity: float,
        group_budget_usdt: float, risk_amount_usdt: float, notional_usdt: float,
        execution_plan: Any,
    ) -> None:
        recorder = getattr(self.db_store, "record_directional_feature_snapshot", None)
        if not callable(recorder):
            return
        try:
            snapshot = build_feature_snapshot(
                signal=signal,
                exchange=exchange,
                symbol=symbol,
                market_type=market_type,
                position_side=position_side,
                strategy_type=strategy_type,
                quantity=quantity,
                risk_budget_usdt=group_budget_usdt,
                risk_amount_usdt=risk_amount_usdt,
                notional_usdt=notional_usdt,
                captured_at_ms=self.clock_ms(),
                execution_plan=execution_plan,
            )
            recorder(position_id, snapshot)
        except Exception as exc:
            # Research telemetry must never block or abort a live entry.
            logger.warning(
                "feature snapshot capture failed for position %s: %s",
                position_id, exc,
            )

    def _mark_emergency(self, position_id: str, reason: str) -> DirectionalExecutionResult:
        try:
            self.position_manager.transition(
                position_id, PositionState.EMERGENCY_EXIT, {"reason": reason}
            )
        except Exception:
            pass
        finally:
            self._halt(reason)
        return DirectionalExecutionResult(position_id, "EMERGENCY_EXIT", reason)

    def resolve_unknown_entry(self, order_record: dict) -> str:
        return resolve_unknown_entry(self, order_record)

    def _emergency_close(
        self, position_id: str, exchange: str, symbol: str,
        position_side: str, quantity: float, entry_order_id: Optional[str],
        protection: Optional[ProtectionResult] = None,
    ) -> DirectionalExecutionResult:
        return emergency_close(
            self, position_id, exchange, symbol, position_side,
            quantity, entry_order_id, protection,
        )

    def _persist_filled_exposure(
        self, position_id: str, order: NormalizedEntryOrder, filled: float
    ) -> bool:
        average = order.average_price
        updates = {
            "quantity": filled,
            "opened_at_ms": self.clock_ms(),
            "notional_usdt": filled * average if average is not None else 0.0,
        }
        if average is not None:
            updates["entry_price"] = average
        try:
            return self.db_store.update_directional_position(position_id, updates)
        except Exception:
            return False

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
        signal_id: Optional[str] = None,
    ) -> DirectionalExecutionResult:
        signal_payload = None
        if signal_id is not None:
            if not str(signal_id).strip():
                raise ValueError("directional signal_id must be non-empty")
            strategy_type = (
                "SPOT_LONG" if signal.action == DirectionalAction.SPOT_LONG
                else "FUTURES_SHORT"
            )
            signal_payload = {
                "signal_id": str(signal_id),
                "profile_id": "directional_v1",
                "route_type": self.order_adapter.market_type,
                "base_asset": str(symbol).split("/")[0],
                "target_notional_usdt": float(notional_usdt),
                "strategy_type": strategy_type,
                "exchange": str(exchange),
                "symbol": str(symbol),
            }
            claim = self.db_store.claim_signal(signal_payload)
            if claim is None:
                self._halt("directional_signal_idempotency_unavailable")
                return DirectionalExecutionResult(
                    "", "HALTED", "durable_signal_idempotency_unavailable"
                )
            if not claim:
                return DirectionalExecutionResult(
                    "", "DUPLICATE_SIGNAL", "signal_already_claimed"
                )
        # One venue position per symbol: the exchange nets fills and holds one
        # position row, so a second entry while another is still non-terminal
        # stacks exposure and makes per-position reconciliation read a wrong
        # total (live 2026-12-15: two XAU rows, database=0.002 exchange=0.004).
        try:
            same_symbol_positions = [
                item for item in self.db_store.load_open_directional_positions()
                if str(item.get("exchange")) == str(exchange)
                and str(item.get("symbol")) == str(symbol)
            ]
        except Exception:
            self._halt("directional_open_position_check_unavailable")
            return DirectionalExecutionResult(
                "", "HALTED", "open_position_check_unavailable"
            )
        if same_symbol_positions:
            return DirectionalExecutionResult(
                "", "DUPLICATE_POSITION", "symbol_position_already_open",
            )
        try:
            result = self._execute_once(
                signal, exchange, symbol, quantity, group_budget_usdt,
                risk_amount_usdt, notional_usdt, execution_plan,
                parent_position_id, price_tolerance,
            )
        except Exception as exc:
            if signal_payload is not None:
                try:
                    self.db_store.record_signal_outcome(
                        signal_payload, {"status": "ERROR", "reason": str(exc)}
                    )
                except Exception:
                    self._halt("directional_signal_error_outcome_persistence_failed")
            raise
        if signal_payload is not None:
            try:
                self.db_store.record_signal_outcome(
                    signal_payload,
                    {
                        "status": result.status,
                        "reason": result.reason,
                        "effective_notional_usdt": float(notional_usdt),
                    },
                )
            except Exception:
                self._halt("directional_signal_outcome_persistence_failed")
        return result

    def _execute_once(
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
        if market_type == "spot" and not protection_supported(
            self.protection_adapter, symbol
        ):
            # Cash spot on a venue without trigger stops can never be protected;
            # refuse before any order (and before reserving risk budget).
            return DirectionalExecutionResult(
                "", "CANCELLED", "protective_stop_unsupported"
            )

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

        if market_type == "spot":
            try:
                baseline = self.order_adapter.fetch_spot_base_balance(symbol)
                if not self.db_store.update_directional_position(
                    position_id, {"pre_entry_base_balance": baseline}
                ):
                    raise RuntimeError("spot base-balance snapshot could not be persisted")
            except Exception as exc:
                self.position_manager.cancel_position(
                    position_id, self.risk_manager,
                    {"reason": f"spot_base_balance_snapshot_failed:{exc}"},
                )
                return DirectionalExecutionResult(
                    position_id, "CANCELLED", f"spot_base_balance_snapshot_failed:{exc}"
                )

        self._capture_feature_snapshot(
            position_id=position_id, signal=signal, exchange=exchange,
            symbol=symbol, market_type=market_type, position_side=position_side,
            strategy_type=strategy_type, quantity=quantity,
            group_budget_usdt=group_budget_usdt, risk_amount_usdt=risk_amount_usdt,
            notional_usdt=notional_usdt, execution_plan=execution_plan,
        )
        client_order_id = new_client_order_id("dir")
        try:
            order = self.order_adapter.place_entry(
                symbol, order_side, quantity, execution_plan, client_order_id
            )
        except Exception as exc:
            if is_definitive_rejection(exc):
                return finalize_rejected_entry(
                    self, position_id, exchange, symbol, order_side, quantity,
                    client_order_id, execution_plan.order_type, str(exc),
                )
            self._record_unknown_entry(
                position_id, exchange, symbol, order_side, quantity,
                client_order_id, execution_plan.order_type, str(exc),
            )
            return self._mark_emergency(position_id, f"entry_submission_uncertain:{exc}")
        if not order.order_id:
            self._record_unknown_entry(
                position_id, exchange, symbol, order_side, quantity,
                client_order_id, execution_plan.order_type, "exchange response missing order id",
            )
            return self._mark_emergency(position_id, "entry_order_id_missing")
        if not self._record_order(position_id, exchange, order, "ENTRY"):
            # The exchange already accepted the order, so a missing audit row
            # must not make us abandon a possible fill. Keep managing the
            # exposure and only close out if the fill itself cannot persist.
            logger.error(
                "entry order audit persistence failed; continuing to manage "
                "position %s exchange order %s", position_id, order.order_id,
            )

        if order.status not in self.TERMINAL_ORDER_STATES:
            order = await_entry_fill(
                self, position_id, exchange, order, symbol, quantity
            )
        if order.status not in self.TERMINAL_ORDER_STATES:
            cancel_error = None
            try:
                self.order_adapter.cancel_entry(order.order_id, symbol)
            except Exception as exc:
                cancel_error = str(exc)
            try:
                order = self.order_adapter.fetch_order(order.order_id, symbol, quantity)
            except Exception as exc:
                reason = f"entry_cancel_state_unavailable:{cancel_error or exc}"
                filled_uncertain = float(order.filled_quantity)
                self._mark_emergency(position_id, reason)
                if filled_uncertain > 0:
                    if not self._persist_filled_exposure(position_id, order, filled_uncertain):
                        logger.error(
                            "could not persist uncertain entry fill for position %s; "
                            "closing exchange exposure anyway", position_id,
                        )
                    else:
                        self.position_manager.transition(
                            position_id, PositionState.POSITION_OPEN,
                            {"filled_quantity": filled_uncertain, "entry_order_state_unknown": True},
                        )
                    return self._emergency_close(
                        position_id, exchange, symbol, position_side, filled_uncertain,
                        order.order_id,
                    )
                return DirectionalExecutionResult(
                    position_id, "EMERGENCY_EXIT", reason
                )
            if order.status not in self.TERMINAL_ORDER_STATES:
                self._record_order(position_id, exchange, order, "ENTRY")
                filled_open = float(order.filled_quantity)
                if filled_open > 0:
                    if not self._persist_filled_exposure(position_id, order, filled_open):
                        logger.error(
                            "could not persist still-open entry fill for position %s; "
                            "closing exchange exposure anyway", position_id,
                        )
                    else:
                        self.position_manager.transition(
                            position_id, PositionState.POSITION_OPEN,
                            {"filled_quantity": filled_open, "entry_order_still_open": True},
                        )
                    self._mark_emergency(position_id, "entry_order_remains_open_after_cancel")
                    return self._emergency_close(
                        position_id, exchange, symbol, position_side, filled_open,
                        order.order_id,
                    )
                return self._mark_emergency(
                    position_id, "entry_order_remains_open_after_cancel"
                )

        if not self._record_order(position_id, exchange, order, "ENTRY"):
            logger.error(
                "final entry order audit persistence failed; continuing to "
                "manage position %s exchange order %s", position_id, order.order_id,
            )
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
            if not self._persist_filled_exposure(position_id, order, filled):
                logger.error(
                    "could not persist abnormal entry fill for position %s; "
                    "closing exchange exposure anyway", position_id,
                )
                self._mark_emergency(position_id, "abnormal_fill_persistence_failed")
                return self._emergency_close(
                    position_id, exchange, symbol, position_side, filled, order.order_id
                )
            self.position_manager.transition(
                position_id, PositionState.POSITION_OPEN,
                {"filled_quantity": filled, "entry_average_price": order.average_price},
            )
            self.position_manager.transition(
                position_id, PositionState.EMERGENCY_EXIT,
                {"reason": "entry_overfill_or_average_price_unavailable"},
            )
            return self._emergency_close(
                position_id, exchange, symbol, position_side, filled, order.order_id
            )

        average = float(order.average_price)
        entry_fee, entry_fee_known = extract_fee_usdt(order.raw_response)
        net_filled = filled
        raw_fee = order.raw_response.get("fee") if isinstance(order.raw_response, dict) else None
        if isinstance(raw_fee, dict) and str(raw_fee.get("currency") or "").upper() == str(symbol.split("/")[0]).upper():
            try:
                base_fee = float(raw_fee.get("cost") or 0.0)
                if math.isfinite(base_fee) and 0.0 <= base_fee < filled:
                    net_filled = filled - base_fee
            except (TypeError, ValueError):
                pass
        # Round the tracked quantity to the same venue precision the protective
        # stop will use; otherwise reconcile sees stop=1.026676 vs DB
        # 1.026676296 and flags the stop invalid (live 2026-12-15).
        quantizer = getattr(self.protection_adapter, "quantize_quantity", None)
        if callable(quantizer):
            try:
                quantized = float(quantizer(symbol, net_filled))
                if math.isfinite(quantized) and 0 < quantized <= filled:
                    net_filled = quantized
            except Exception:
                pass
        entry_updates = {
            "entry_price": average,
            "quantity": net_filled,
            "notional_usdt": net_filled * average,
            "opened_at_ms": self.clock_ms(),
        }
        if entry_fee_known:
            entry_updates["entry_fee_usdt"] = entry_fee
        if not self.db_store.update_directional_position(position_id, entry_updates):
            self._mark_emergency(position_id, "entry_fill_persistence_failed")
            return self._emergency_close(
                position_id, exchange, symbol, position_side, filled, order.order_id
            )
        if not entry_fee_known:
            # Entry fee is part of realized PnL; without it the position can
            # never be reported as verified net PnL.
            try:
                self.db_store.update_directional_position(
                    position_id, {"pnl_status": "INCOMPLETE"}
                )
            except Exception:
                pass
        try:
            self.position_manager.transition(
                position_id, PositionState.POSITION_OPEN,
                {"filled_quantity": filled, "average_price": average},
            )
            self.position_manager.transition(
                position_id, PositionState.PROTECTION_PENDING,
                {"stop_price": signal.initial_stop},
            )
        except Exception as exc:
            self._mark_emergency(position_id, f"position_state_persistence_failed:{exc}")
            return self._emergency_close(
                position_id, exchange, symbol, position_side, filled, order.order_id
            )
        try:
            protection = self.position_manager.protect_position(
                position_id, self.protection_adapter, net_filled,
                signal.initial_stop, new_client_order_id("sl"), price_tolerance,
            )
        except Exception as exc:
            protection = ProtectionResult(
                False, None, "protection_manager_error", str(exc), True
            )
            self._mark_emergency(position_id, f"protection_manager_error:{exc}")
            return self._emergency_close(
                position_id, exchange, symbol, position_side, filled,
                order.order_id, protection,
            )
        if protection.protected:
            return DirectionalExecutionResult(
                position_id, "PROTECTED", "entry_and_exchange_stop_verified",
                filled, order.order_id, protection,
            )

        return self._emergency_close(
            position_id, exchange, symbol, position_side, filled,
            order.order_id, protection,
        )
