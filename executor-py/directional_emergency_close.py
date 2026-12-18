"""Emergency-close orchestration for directional entries.

Extracted from ``directional_order_executor.py`` to keep that module under the
SonarQube 500-line limit. The helper drives the exchange close through the
executor's order adapter and owns the position/risk finalization contract.

A verified close must never leave the position with a NULL realised PnL and no
PnL event: this path uses the same accounting module as the exit manager.
"""

from typing import Optional


def _estimated_exit_price(position):
    import math

    entry_raw = position.get("entry_price")
    try:
        entry = float(entry_raw) if entry_raw not in (None, "") else None
    except (TypeError, ValueError):
        entry = None
    try:
        quantity = float(position.get("quantity") or 0.0)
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
        price = entry + unreal / quantity if side == "LONG" else entry - unreal / quantity
        if math.isfinite(price) and price > 0:
            return price, "last_unrealized_mark"
    if entry is not None and math.isfinite(entry) and entry > 0:
        return entry, "entry_price_fallback"
    return None, "unavailable"


def _record_estimated_emergency_pnl(
    executor, position_id, current_position, raw_order=None, order_id=None,
):
    from directional_pnl_accounting import finalize_pnl, record_pnl_event

    try:
        quantity = float(current_position.get("quantity") or 0.0)
    except (TypeError, ValueError):
        quantity = 0.0
    if quantity <= 1e-12:
        return {}, None, "unavailable"
    exit_price, source = _estimated_exit_price(current_position)
    raw = raw_order if isinstance(raw_order, dict) else {}
    identifier = str(order_id or raw.get("id") or f"estimated-{position_id}")
    persisted, status, _halt = record_pnl_event(
        executor.db_store, current_position, identifier, exit_price, quantity,
        raw, executor.funding_provider, executor.clock_ms,
        quantity_inferred=True, include_entry_fee=True,
    )
    if not persisted:
        return {}, exit_price, source
    updates = finalize_pnl(
        current_position, exit_price, quantity, raw, "emergency_close_verified",
        0.0, executor.funding_provider, executor.clock_ms, fill_verified=False,
    )
    try:
        executor.db_store.record_directional_event(
            position_id, "EMERGENCY_CLOSE_PNL_ESTIMATED", {
                "reason": "emergency_close_verified",
                "source": source,
                "exit_price": exit_price,
                "closed_quantity": quantity,
                "pnl_status": updates.get("pnl_status"),
            },
        )
    except Exception:
        pass
    return updates, exit_price, source


def emergency_close(
    executor,
    position_id: str,
    exchange: str,
    symbol: str,
    position_side: str,
    quantity: float,
    entry_order_id: Optional[str],
    protection=None,
):
    # Imported lazily: directional_order_executor imports this module.
    from directional_order_executor import DirectionalExecutionResult
    from directional_pnl_accounting import (
        finalize_pnl, order_reference_price, record_pnl_event,
    )

    try:
        current_position = executor.position_manager._load_position(position_id)
        close_order, flat = executor.order_adapter.close_position(
            symbol, position_side, quantity,
            current_position.get("pre_entry_base_balance"),
        )
    except Exception as exc:
        halt_reason = f"emergency_close_uncertain:{exc}"
        executor._halt(halt_reason)
        try:
            executor.db_store.record_directional_event(
                position_id, "EMERGENCY_CLOSE_UNCERTAIN", {"reason": halt_reason}
            )
        except Exception:
            pass
        return DirectionalExecutionResult(
            position_id, "EMERGENCY_EXIT", "emergency_close_uncertain",
            quantity, entry_order_id, protection, False,
        )
    close_side = "sell" if position_side == "LONG" else "buy"
    if flat and close_order is None:
        try:
            fallback, _fallback_price, _source = _record_estimated_emergency_pnl(
                executor, position_id, current_position,
            )
            closed_at_ms = executor.clock_ms()
            if fallback:
                updates = fallback
                status = str(updates.get("pnl_status") or "INCOMPLETE")
                exit_reason = "emergency_position_already_flat_pnl_estimated"
                updates.update({
                    "quantity": 0.0, "unrealized_pnl_usdt": 0.0,
                    "protection_status": "NOT_REQUIRED", "exchange_stop_order_id": None,
                    "exit_reason": exit_reason,
                    "closed_at_ms": updates.get("closed_at_ms") or closed_at_ms,
                })
            else:
                status = "INCOMPLETE"
                exit_reason = "emergency_position_already_flat"
                updates = {
                    "quantity": 0.0, "pnl_status": "INCOMPLETE",
                    "unrealized_pnl_usdt": 0.0,
                    "protection_status": "NOT_REQUIRED", "exchange_stop_order_id": None,
                    "exit_reason": exit_reason, "closed_at_ms": closed_at_ms,
                }
            if not executor.db_store.record_directional_event(
                position_id, "EMERGENCY_POSITION_ALREADY_FLAT",
                {"reason": "exchange_flat_verified", "pnl_status": status},
            ):
                raise RuntimeError("already-flat event could not be persisted")
            if not executor.db_store.update_directional_position(position_id, updates):
                raise RuntimeError("already-flat position update could not be persisted")
            executor.position_manager.close_position(
                position_id, executor.risk_manager,
                {
                    "exit_reason": exit_reason, "pnl_status": status,
                    "closed_at_ms": updates.get("closed_at_ms"),
                },
            )
        except Exception as exc:
            executor._halt(f"already_flat_finalize_failed:{exc}")
            return DirectionalExecutionResult(
                position_id, "CLOSED_RISK_RELEASE_PENDING",
                "exchange_flat_but_database_finalize_failed",
                quantity, entry_order_id, protection, True,
            )
        return DirectionalExecutionResult(
            position_id, "CLOSED", "exchange_already_flat_pnl_recorded",
            quantity, entry_order_id, protection, True,
        )
    recorded = executor._record_close_order(
        position_id, exchange, symbol, close_side, quantity, close_order
    )
    if not (flat and recorded):
        executor._halt("emergency_close_not_verified_or_not_persisted")
        return DirectionalExecutionResult(
            position_id, "EMERGENCY_EXIT", "emergency_close_not_verified_or_not_persisted",
            quantity, entry_order_id, protection, False,
        )

    exit_price = order_reference_price(close_order)
    filled_raw = float(close_order.get("filled") or 0.0)
    closed_quantity = (
        executor.order_adapter._order_amount_to_base(symbol, filled_raw)
        if executor.order_adapter.market_type == "linear_perpetual"
        else filled_raw
    )
    quantity_inferred = False
    if closed_quantity <= 1e-12:
        # The exchange confirmed the position is flat, so the tracked quantity
        # was closed even when the order payload omits fill details. Record it
        # as ESTIMATED instead of closing with no PnL record at all.
        tracked = float(current_position.get("quantity") or 0.0)
        if tracked > 1e-12:
            closed_quantity = tracked
            quantity_inferred = True

    halt_reason = None
    if closed_quantity > 0 and exit_price is not None:
        persisted, _status, halt_reason = record_pnl_event(
            executor.db_store, current_position, str(close_order.get("id") or ""),
            exit_price, closed_quantity, close_order,
            executor.funding_provider, executor.clock_ms,
            quantity_inferred=quantity_inferred,
            include_entry_fee=True,
        )
        if not persisted:
            executor._halt("emergency_close_pnl_event_persistence_failed")
            return DirectionalExecutionResult(
                position_id, "EMERGENCY_EXIT",
                "exchange_flat_but_pnl_event_persistence_failed",
                quantity, entry_order_id, protection, False,
            )
        updates = finalize_pnl(
            current_position, exit_price, closed_quantity, close_order,
            "emergency_close_verified", 0.0,
            executor.funding_provider, executor.clock_ms,
            fill_verified=not quantity_inferred,
        )
    else:
        # No trustworthy exit price or quantity from the close order: recover
        # an estimated PnL from the last mark/entry price and keep an explicit
        # audit trail instead of leaving a NULL realized PnL with no record.
        fallback, fallback_price, _source = _record_estimated_emergency_pnl(
            executor, position_id, current_position,
            raw_order=close_order, order_id=str(close_order.get("id") or ""),
        )
        if fallback:
            updates = fallback
            if exit_price is None:
                exit_price = fallback_price
        else:
            try:
                executor.db_store.record_directional_event(
                    position_id, "EMERGENCY_CLOSE_PNL_UNAVAILABLE", {
                        "reason": "emergency_close_verified",
                        "exit_price": exit_price,
                        "closed_quantity": closed_quantity,
                        "quantity_inferred": quantity_inferred,
                        "pnl_status": "INCOMPLETE",
                    },
                )
            except Exception as exc:
                executor._halt(f"emergency_close_pnl_gap_unrecorded:{exc}")
            updates = {
                "quantity": 0.0, "pnl_status": "INCOMPLETE",
                "unrealized_pnl_usdt": 0.0,
                "exit_reason": "emergency_close_verified",
                "closed_at_ms": executor.clock_ms(),
                "last_exit_price": exit_price,
            }
    updates.update({
        "protection_status": "NOT_REQUIRED",
        "exchange_stop_order_id": None,
    })
    updates.setdefault("exit_reason", "emergency_close_verified")
    if updates.get("closed_at_ms") is None:
        updates["closed_at_ms"] = executor.clock_ms()
    try:
        if not executor.db_store.update_directional_position(position_id, updates):
            raise RuntimeError("emergency-close position update could not be persisted")
        executor.position_manager.close_position(
            position_id, executor.risk_manager,
            {
                "exit_reason": updates.get("exit_reason") or "emergency_close_verified",
                "exit_price": updates.get("last_exit_price"),
                "pnl_status": updates.get("pnl_status"),
                "closed_at_ms": updates.get("closed_at_ms"),
            },
        )
    except Exception as exc:
        executor._halt(f"emergency_close_database_finalize_failed:{exc}")
        return DirectionalExecutionResult(
            position_id, "CLOSED_RISK_RELEASE_PENDING",
            "exchange_flat_but_database_finalize_failed",
            quantity, entry_order_id, protection, True,
        )
    if halt_reason:
        executor._halt(halt_reason)
    return DirectionalExecutionResult(
        position_id, "CLOSED", "emergency_close_verified",
        quantity, entry_order_id, protection, True,
    )
