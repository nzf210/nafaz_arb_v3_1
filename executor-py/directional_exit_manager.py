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

    _EXIT_HALT_PREFIX = "auto:directional_exit:"
    _EXIT_RECOVERY_REASON = "emergency_exit_recovery_retry"

    def _clear_resolved_exit_halt(self, position_id: str, pnl_status: str) -> bool:
        """Clear the recovery halt after a safe completed close.

        Only the exact exit-owned recovery reason is cleared: VERIFIED and
        ESTIMATED PnL both entered the ledger, while an INCOMPLETE result keeps
        the fail-closed halt. Another open EMERGENCY_EXIT position keeps it too,
        and a manual/other component reason is never overwritten.
        """
        if str(pnl_status or "").upper() not in ("VERIFIED", "ESTIMATED"):
            return False
        current = self.redis.get("core:kill_switch_reason")
        if isinstance(current, bytes):
            current = current.decode("utf-8")
        current = str(current or "")
        if current != (
            f"{self._EXIT_HALT_PREFIX}{self._EXIT_RECOVERY_REASON}"
        ):
            return False
        loader = getattr(self.db_store, "load_open_directional_positions", None)
        if not callable(loader):
            return False
        try:
            open_positions = loader()
        except Exception:
            return False
        for position in open_positions or []:
            if str(position.get("position_id")) == str(position_id):
                continue
            if str(position.get("status") or "") == PositionState.EMERGENCY_EXIT.value:
                return False
        self.redis.set("core:kill_switch_reason", "")
        self.redis.set("core:kill_switch", "false")
        return True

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

    def _mark_stop_order_status(self, position: dict, status: str, raw: Optional[dict] = None) -> None:
        order_id = position.get("exchange_stop_order_id")
        updater = getattr(self.db_store, "update_directional_order_status", None)
        if not order_id or not callable(updater):
            return
        try:
            updater(str(order_id), status, raw if isinstance(raw, dict) else None)
        except Exception:
            pass

    @staticmethod
    def _stop_is_filled(stop_order: Any) -> bool:
        if stop_order is None:
            return False
        filled = float(getattr(stop_order, "filled_quantity", 0.0) or 0.0)
        status = str(getattr(stop_order, "status", "") or "").lower()
        return filled > 1e-12 or status == "filled"

    def _fetch_protective_stop(self, position: dict):
        order_id = position.get("exchange_stop_order_id")
        fetch = getattr(self.protection_adapter, "fetch_stop_order", None)
        if not order_id or not callable(fetch):
            return None
        try:
            return fetch(str(order_id), position["symbol"])
        except Exception:
            return None

    def _inspect_stop_after_cancel_failure(self, position: dict) -> str:
        order_id = position.get("exchange_stop_order_id")
        fetch = getattr(self.protection_adapter, "fetch_stop_order", None)
        if not order_id or not callable(fetch):
            return "unknown"
        try:
            final = fetch(str(order_id), position["symbol"])
        except Exception as exc:
            text = str(exc).lower()
            if any(token in text for token in ("51603", "not found", "does not exist")):
                return "canceled"
            return "unknown"
        if self._stop_is_filled(final):
            return "filled"
        status = str(getattr(final, "status", "") or "").lower()
        if status in ("canceled", "cancelled", "expired", "rejected", "closed"):
            return "canceled"
        return "unknown"

    def _cancel_stop(self, position: dict) -> str:
        """Return canceled/filled/unverified for the position's current stop."""
        order_id = position.get("exchange_stop_order_id")
        if not order_id:
            return "canceled"
        cancel = getattr(self.protection_adapter, "cancel_stop_order", None)
        if not callable(cancel):
            return "unverified"
        try:
            canceled = bool(cancel(order_id, position["symbol"]))
        except Exception:
            canceled = False
        if canceled:
            self._mark_stop_order_status(position, "canceled")
            return "canceled"
        outcome = self._inspect_stop_after_cancel_failure(position)
        if outcome == "filled":
            return "filled"
        if outcome == "canceled":
            self._mark_stop_order_status(position, "canceled")
            return "canceled"
        return "unverified"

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

    def _resolve_stop_fill(self, position: dict, stop_order: Any) -> tuple[float, Optional[float], dict]:
        order_id = str(
            getattr(stop_order, "order_id", None)
            or position.get("exchange_stop_order_id") or ""
        )
        filled = float(getattr(stop_order, "filled_quantity", 0.0) or 0.0)
        exit_price_raw = getattr(stop_order, "average_price", None)
        try:
            exit_price = float(exit_price_raw) if exit_price_raw not in (None, "") else None
        except (TypeError, ValueError):
            exit_price = None
        raw_order: dict = {"id": order_id, "filled": filled, "average": exit_price}
        detail_fetch = getattr(self.protection_adapter, "fetch_stop_fill_order", None)
        details = None
        if callable(detail_fetch) and order_id:
            try:
                details = detail_fetch(order_id, position["symbol"])
            except Exception:
                details = None
        if isinstance(details, dict):
            try:
                detail_filled = float(details.get("filled") or 0.0)
            except (TypeError, ValueError):
                detail_filled = 0.0
            detail_price = order_reference_price(details)
            if detail_filled > 1e-12:
                filled = detail_filled
                raw_order["filled"] = filled
            if detail_price is not None:
                exit_price = float(detail_price)
                raw_order["average"] = exit_price
            for key in ("fee", "fees", "info"):
                if details.get(key) is not None:
                    raw_order[key] = details[key]
        else:
            fetch_order = getattr(self.order_adapter, "fetch_order", None)
            if callable(fetch_order) and order_id:
                try:
                    venue_order = fetch_order(order_id, position["symbol"], filled or 1.0)
                    venue_filled = float(getattr(venue_order, "filled_quantity", 0.0) or 0.0)
                    venue_price = getattr(venue_order, "average_price", None)
                    venue_raw = getattr(venue_order, "raw_response", None)
                    if venue_filled > 1e-12:
                        filled = venue_filled
                        raw_order["filled"] = filled
                    if venue_price is not None:
                        exit_price = float(venue_price)
                        raw_order["average"] = exit_price
                    if isinstance(venue_raw, dict):
                        for key in ("fee", "fees", "info"):
                            if venue_raw.get(key) is not None:
                                raw_order[key] = venue_raw[key]
                except Exception:
                    pass
        return filled, exit_price, raw_order

    @staticmethod
    def _estimate_exit_price(position: dict) -> tuple[Optional[float], str]:
        entry_raw = position.get("entry_price")
        try:
            entry = float(entry_raw) if entry_raw not in (None, "") else None
        except (TypeError, ValueError):
            entry = None
        quantity_raw = position.get("quantity")
        try:
            quantity = float(quantity_raw or 0.0)
        except (TypeError, ValueError):
            quantity = 0.0
        unreal_raw = position.get("unrealized_pnl_usdt")
        try:
            unreal = float(unreal_raw) if unreal_raw not in (None, "") else None
        except (TypeError, ValueError):
            unreal = None
        side = str(position.get("side") or "").upper()
        if (
            entry is not None and math.isfinite(entry) and entry > 0
            and quantity > 1e-12 and unreal is not None and math.isfinite(unreal)
            and side in ("LONG", "SHORT")
        ):
            # Monitor persists last unrealized PnL from the current mark; use
            # it to recover an estimated exit price when the venue omits fill.
            price = entry + unreal / quantity if side == "LONG" else entry - unreal / quantity
            if math.isfinite(price) and price > 0:
                return price, "last_unrealized_mark"
        last_exit_raw = position.get("last_exit_price")
        try:
            last_exit = float(last_exit_raw) if last_exit_raw not in (None, "") else None
        except (TypeError, ValueError):
            last_exit = None
        if last_exit is not None and math.isfinite(last_exit) and last_exit > 0:
            return last_exit, "last_exit_price"
        if entry is not None and math.isfinite(entry) and entry > 0:
            return entry, "entry_price_fallback"
        return None, "unavailable"

    def _fallback_pnl_updates(
        self, position: dict, current_position: dict, reason: str,
        raw_order: Optional[dict] = None, order_id: Optional[str] = None,
    ) -> dict:
        """Always persist an estimated close PnL when venue fills are missing.

        Emergency closes used to finish with realized_pnl_usdt NULL and no PnL
        event, hiding the loss from operators. Use the last monitor mark (or
        entry price as the final fallback), keep status INCOMPLETE/ESTIMATED
        when fees/price are not verified, and leave an explicit audit event.
        """
        tracked = float(current_position.get("quantity") or 0.0)
        if tracked <= 1e-12:
            tracked = float(position.get("quantity") or 0.0)
        if tracked <= 1e-12:
            return {}
        exit_price, source = self._estimate_exit_price(current_position)
        raw = raw_order if isinstance(raw_order, dict) else {}
        identifier = str(order_id or raw.get("id") or f"estimated-{position['position_id']}")
        if not self._record_pnl_event(
            current_position, identifier, exit_price, tracked, raw,
            quantity_inferred=True, include_entry_fee=True,
        ):
            return {}
        updates = self._finalize_pnl(
            current_position, exit_price, tracked, raw, reason, 0.0,
            fill_verified=False,
        )
        try:
            self._event(position["position_id"], "EMERGENCY_CLOSE_PNL_ESTIMATED", {
                "reason": reason,
                "source": source,
                "exit_price": exit_price,
                "closed_quantity": tracked,
                "pnl_status": updates.get("pnl_status"),
            })
        except Exception:
            pass
        return updates

    def _close_from_protective_stop(self, position: dict, current_state, reason: str):
        """Settle a position whose exchange protective stop already filled.

        Returns an ExitExecutionResult, or None when the stop is not proven
        filled. This keeps an already-filled stop (OKX sCode 51400 on cancel)
        from being escalated into an emergency market close.
        """
        position_id = position["position_id"]
        stop_order = self._fetch_protective_stop(position)
        if not self._stop_is_filled(stop_order):
            return None
        filled, exit_price, raw_order = self._resolve_stop_fill(position, stop_order)
        tracked = float(position.get("quantity") or 0.0)
        close_qty = min(filled, tracked) if tracked > 1e-12 else filled
        if close_qty <= 1e-12:
            return None
        estimated = False
        if exit_price is None:
            exit_price, _source = self._estimate_exit_price(position)
            estimated = True
        order_id = str(raw_order.get("id") or position.get("exchange_stop_order_id") or "")
        if not self._record_pnl_event(
            position, order_id, exit_price, close_qty, raw_order,
            quantity_inferred=estimated, include_entry_fee=True,
        ):
            self._halt("protective_stop_fill_pnl_event_persistence_failed")
            return ExitExecutionResult(
                position_id, "PROTECTIVE_STOP_FILLED", "EMERGENCY_EXIT",
                "protective_stop_fill_pnl_event_persistence_failed",
                close_qty, 0.0, order_id,
            )
        pnl_updates = self._finalize_pnl(
            position, exit_price, close_qty, raw_order, "protective_stop_filled",
            0.0, fill_verified=not estimated,
        )
        pnl_updates.update({
            "quantity": 0.0, "protection_status": "NOT_REQUIRED",
            "exchange_stop_order_id": None,
        })
        try:
            # Mark the stop order while the position still carries its id;
            # the final update below clears exchange_stop_order_id.
            self._mark_stop_order_status(position, "closed", raw_order)
            self._update(position_id, pnl_updates)
            self._event(position_id, "PROTECTIVE_STOP_FILL_BACKFILLED", {
                "reason": reason,
                "exit_price": exit_price,
                "closed_quantity": close_qty,
                "stop_order_id": order_id,
                "pnl_status": pnl_updates.get("pnl_status"),
            })
            if current_state != PositionState.EMERGENCY_EXIT:
                self.position_manager.transition(
                    position_id, PositionState.EXIT_PENDING,
                    {"reason": "protective_stop_filled"},
                )
            self.position_manager.close_position(
                position_id, self.risk_manager,
                {
                    "exit_reason": "protective_stop_filled",
                    "exit_price": exit_price,
                    "pnl_status": pnl_updates.get("pnl_status"),
                    "closed_at_ms": pnl_updates.get("closed_at_ms"),
                },
            )
            self._clear_resolved_exit_halt(position_id, pnl_updates.get("pnl_status"))
        except Exception as exc:
            self._halt(f"protective_stop_fill_finalize_failed:{exc}")
            return ExitExecutionResult(
                position_id, "PROTECTIVE_STOP_FILLED", "EMERGENCY_EXIT",
                f"protective_stop_fill_finalize_failed:{exc}",
                close_qty, 0.0, order_id,
            )
        return ExitExecutionResult(
            position_id, "PROTECTIVE_STOP_FILLED", "CLOSED",
            "protective_stop_fill_backfilled", close_qty, 0.0,
            order_id, position.get("exchange_stop_order_id"),
        )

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
            backfill = self._backfill_stop_fill_pnl(position, current_position, reason)
            backfill_reason = "protective_stop_fill_backfilled" if backfill else None
            if not backfill:
                backfill = self._backfill_close_order_pnl(position, current_position, reason)
                if backfill:
                    backfill_reason = "close_order_fill_backfilled"
            if not backfill:
                backfill = self._fallback_pnl_updates(position, current_position, reason)
                if backfill:
                    backfill_reason = "exchange_already_flat_pnl_estimated"
            if backfill:
                status = str(backfill.get("pnl_status") or "INCOMPLETE")
                backfill.update({
                    "quantity": 0.0, "protection_status": "NOT_REQUIRED",
                    "exchange_stop_order_id": None,
                    "exit_reason": reason,
                })
                if backfill.get("closed_at_ms") is None:
                    backfill["closed_at_ms"] = self.clock_ms()
                self._update(position["position_id"], backfill)
                self.position_manager.close_position(
                    position["position_id"], self.risk_manager,
                    {
                        "exit_reason": reason, "exchange_flat_verified": True,
                        "pnl_status": status,
                        "closed_at_ms": backfill.get("closed_at_ms"),
                    },
                )
                self._clear_resolved_exit_halt(position["position_id"], status)
                return ExitExecutionResult(
                    position["position_id"], "EMERGENCY_CLOSE", "CLOSED",
                    backfill_reason, quantity, float(backfill.get("realized_pnl_usdt") or 0.0),
                )
            try:
                closed_at_ms = self.clock_ms()
                self._event(position["position_id"], "EMERGENCY_POSITION_ALREADY_FLAT", {
                    "reason": reason, "pnl_status": "INCOMPLETE",
                })
                self._update(position["position_id"], {
                    "quantity": 0.0, "pnl_status": "INCOMPLETE",
                    "unrealized_pnl_usdt": 0.0,
                    "protection_status": "NOT_REQUIRED", "exchange_stop_order_id": None,
                    "exit_reason": reason, "closed_at_ms": closed_at_ms,
                })
                self.position_manager.close_position(
                    position["position_id"], self.risk_manager,
                    {
                        "exit_reason": reason, "exchange_flat_verified": True,
                        "pnl_status": "INCOMPLETE", "closed_at_ms": closed_at_ms,
                    },
                )
                self._clear_resolved_exit_halt(position["position_id"], "INCOMPLETE")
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
                # No trustworthy exit price or quantity from the close order:
                # recover an estimated PnL from the last mark/entry price while
                # keeping an explicit audit trail, instead of leaving a NULL
                # realized PnL that hides the emergency close result.
                fallback = self._fallback_pnl_updates(
                    position, current_position, reason,
                    raw_order=order, order_id=str(order.get("id") or ""),
                )
                if fallback:
                    updates = fallback
                    if exit_price is None:
                        exit_price = updates.get("last_exit_price")
                else:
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
                        "closed_at_ms": self.clock_ms(),
                        "last_exit_price": exit_price,
                    }
            updates.update({
                "protection_status": "NOT_REQUIRED",
                "exchange_stop_order_id": None,
                "exit_reason": reason,
            })
            if updates.get("closed_at_ms") is None:
                updates["closed_at_ms"] = self.clock_ms()
            try:
                self._update(position["position_id"], updates)
                self.position_manager.close_position(
                    position["position_id"], self.risk_manager,
                    {
                        "exit_reason": reason, "emergency_close_verified": True,
                        "pnl_status": updates.get("pnl_status"),
                        "closed_at_ms": updates.get("closed_at_ms"),
                    },
                )
                self._clear_resolved_exit_halt(
                    position["position_id"], updates.get("pnl_status"),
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
        position = self.position_manager._load_position(position_id, include_closed=True)
        current_state = PositionState(position["status"])
        if current_state in (PositionState.CLOSED, PositionState.CANCELLED):
            # A close can win the race between the monitor snapshot and this
            # retry. A terminal row is already settled: skip it instead of
            # raising and halting the whole monitor.
            self._clear_resolved_exit_halt(position_id, position.get("pnl_status"))
            return ExitExecutionResult(
                position_id, "EMERGENCY_RECOVERY", current_state.value,
                "position_already_terminal", remaining_quantity=0.0,
            )
        if current_state != PositionState.EMERGENCY_EXIT:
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
        settled = self._close_from_protective_stop(
            position, PositionState.EMERGENCY_EXIT,
            "emergency_exit_stop_fill_recovery",
        )
        if settled is not None:
            return settled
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
            self._mark_stop_order_status(current_position, "canceled")
            return self._finalize_pnl(
                current_position, float(exit_price), filled, raw_order, reason, 0.0,
                fill_verified=True,
            )
        return {}

    def _backfill_stop_fill_pnl(self, position: dict, current_position: dict, reason: str) -> dict:
        """Recover exit PnL when the protective stop itself closed the position.

        Reconcile flips a position to EMERGENCY_EXIT on the quantity drift the
        venue stop fill creates, before anyone observes the fill. The stop
        order read-back plus venue fill history still carries the real fill
        (quantity, average price, fee), so the close can be recorded with
        exchange-verified PnL instead of the blanket INCOMPLETE that used to
        hide every stop-out.
        """
        stop_id = position.get("exchange_stop_order_id") or current_position.get("exchange_stop_order_id")
        if not stop_id:
            return {}
        try:
            stop_order = self.protection_adapter.fetch_stop_order(str(stop_id), position["symbol"])
        except Exception:
            return {}
        if not self._stop_is_filled(stop_order):
            return {}
        filled, exit_price, raw_order = self._resolve_stop_fill(current_position, stop_order)
        if filled <= 1e-12 or exit_price is None:
            return {}
        tracked = float(current_position.get("quantity") or 0.0)
        close_qty = min(filled, tracked) if tracked > 1e-12 else filled
        if not self._record_pnl_event(
            current_position, str(raw_order.get("id") or stop_id), float(exit_price),
            close_qty, raw_order, include_entry_fee=True,
        ):
            return {}
        try:
            self._event(position["position_id"], "PROTECTIVE_STOP_FILL_BACKFILLED", {
                "reason": reason, "exit_price": float(exit_price), "closed_quantity": close_qty,
                "stop_order_id": str(raw_order.get("id") or stop_id),
            })
        except Exception:
            pass
        self._mark_stop_order_status(current_position, "closed", raw_order)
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
