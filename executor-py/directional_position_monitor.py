"""Continuous monitoring loop; exits remain active even when new entries are halted."""

import threading
import time
from typing import Any, Dict, List, Tuple

from directional_exit_policy import ExitExecutionResult
from directional_lifecycle import PositionState
from directional_valuation import unrealized_pnl_usdt


class DirectionalPositionMonitor:
    def __init__(
        self,
        db_store: Any,
        market_data_providers: Dict[Tuple[str, str], Any],
        exit_managers: Dict[Tuple[str, str], Any],
        redis_client: Any,
        interval_seconds: float = 300.0,
        clock=None,
        sleeper=None,
        exit_manager_factory=None,
        active_routes=None,
    ):
        if interval_seconds <= 0:
            raise ValueError("position monitor interval must be > 0")
        self.db_store = db_store
        self.market_data_providers = dict(market_data_providers)
        self.exit_managers = dict(exit_managers)
        self.exit_manager_factory = exit_manager_factory
        self.active_routes = set(active_routes) if active_routes is not None else None
        self.redis = redis_client
        self.interval_seconds = interval_seconds
        self.clock = clock or time.time
        self.sleeper = sleeper or time.sleep
        # Serializes exit work between the monitor thread and Telegram's manual
        # close so the same position can never be closed twice concurrently.
        self._exit_lock = threading.Lock()

    def _halt(self, reason: str) -> None:
        try:
            current = self.redis.get("core:kill_switch_reason")
            if isinstance(current, bytes):
                current = current.decode("utf-8")
            if not current or str(current).startswith("auto:directional_monitor:"):
                self.redis.set("core:kill_switch_reason", f"auto:directional_monitor:{reason}")
            self.redis.set("core:kill_switch", "true")
        except Exception:
            # Monitoring and exchange-side protection checks must keep running offline.
            return

    def _record_unrealized(self, position: dict, current_price: float) -> None:
        value = unrealized_pnl_usdt(position, current_price)
        if value is None:
            return
        updater = getattr(self.db_store, "update_directional_position", None)
        if not callable(updater):
            return
        try:
            updater(position["position_id"], {"unrealized_pnl_usdt": value})
        except Exception:
            # Unrealized reporting is not a safety check; keep monitoring.
            return

    def manual_close(self, position_id: str) -> ExitExecutionResult:
        """Operator-triggered close, serialized against the monitor loop."""
        if not self._exit_lock.acquire(timeout=5.0):
            return ExitExecutionResult(
                position_id, "MANUAL_CLOSE", "BUSY", "another_exit_in_progress",
            )
        try:
            position = next(
                (
                    item for item in self.db_store.load_open_directional_positions()
                    if str(item.get("position_id")) == str(position_id)
                ),
                None,
            )
            if position is None:
                return ExitExecutionResult(
                    position_id, "MANUAL_CLOSE", "NOT_FOUND", "position_not_open",
                )
            key = (str(position["exchange"]), str(position["market_type"]))
            if self.active_routes is not None and key not in self.active_routes:
                return ExitExecutionResult(
                    position_id, "MANUAL_CLOSE", "ROUTE_UNAVAILABLE",
                    "exit_route_not_active",
                )
            symbol = str(position["symbol"])
            exit_manager = (
                self.exit_managers.get((*key, symbol))
                or self.exit_managers.get(key)
            )
            if exit_manager is None and callable(self.exit_manager_factory):
                try:
                    exit_manager = self.exit_manager_factory(position)
                except Exception as exc:
                    return ExitExecutionResult(
                        position_id, "MANUAL_CLOSE", "UNAVAILABLE",
                        f"exit_manager_factory_failed:{exc}",
                    )
                if exit_manager is not None:
                    self.exit_managers[(*key, symbol)] = exit_manager
            if exit_manager is None or not callable(
                getattr(exit_manager, "manual_close", None)
            ):
                return ExitExecutionResult(
                    position_id, "MANUAL_CLOSE", "UNAVAILABLE",
                    "manual_close_unavailable",
                )
            return exit_manager.manual_close(position_id)
        finally:
            self._exit_lock.release()

    def scan_once(self) -> List[Any]:
        results = []
        positions = self.db_store.load_open_directional_positions()
        monitorable = {
            PositionState.PROTECTED.value,
            PositionState.PARTIAL_EXIT.value,
            PositionState.TRAILING.value,
            PositionState.EMERGENCY_EXIT.value,
        }
        for position in positions:
            status = position.get("status")
            if status not in monitorable:
                continue
            key = (str(position["exchange"]), str(position["market_type"]))
            if self.active_routes is not None and key not in self.active_routes:
                continue
            provider = self.market_data_providers.get(key)
            exit_manager = self.exit_managers.get((*key, str(position["symbol"]))) or self.exit_managers.get(key)
            if exit_manager is None and callable(self.exit_manager_factory):
                try:
                    exit_manager = self.exit_manager_factory(position)
                    if exit_manager is not None:
                        self.exit_managers[(*key, str(position["symbol"]))] = exit_manager
                except Exception as exc:
                    reason = f"exit_monitor_factory_failed:{exc}"
                    self._halt(reason)
                    self.db_store.record_directional_event(
                        position["position_id"], "POSITION_MONITOR_UNAVAILABLE",
                        {"reason": reason},
                    )
                    continue
            if status == PositionState.EMERGENCY_EXIT.value:
                if exit_manager is None or not callable(getattr(exit_manager, "retry_emergency_exit", None)):
                    reason = f"missing_emergency_recovery_dependency:{key}"
                    self._halt(reason)
                    self.db_store.record_directional_event(
                        position["position_id"], "EMERGENCY_RECOVERY_UNAVAILABLE",
                        {"reason": reason},
                    )
                    continue
                try:
                    with self._exit_lock:
                        results.append(
                            exit_manager.retry_emergency_exit(position["position_id"])
                        )
                except Exception as exc:
                    self._halt(f"emergency_recovery_failed:{exc}")
                continue
            if provider is None or exit_manager is None:
                reason = f"missing_exit_monitor_dependencies:{key}"
                self._halt(reason)
                self.db_store.record_directional_event(
                    position["position_id"], "POSITION_MONITOR_UNAVAILABLE",
                    {"reason": reason},
                )
                continue
            try:
                snapshot = provider.monitor(position["symbol"])
                self._record_unrealized(position, snapshot.current_price)
                with self._exit_lock:
                    result = exit_manager.process_update(
                        position_id=position["position_id"],
                        current_price=snapshot.current_price,
                        regime=snapshot.regime,
                        atr_1h=snapshot.atr_1h,
                        swing_low_1h=snapshot.swing_low_1h,
                        swing_high_1h=snapshot.swing_high_1h,
                    )
                results.append(result)
            except Exception as exc:
                reason = f"position_monitor_error:{exc}"
                self._halt(reason)
                try:
                    self.db_store.record_directional_event(
                        position["position_id"], "POSITION_MONITOR_ERROR",
                        {"reason": reason},
                    )
                except Exception:
                    pass
        return results

    def run_forever(
        self, interval_seconds: float = None, stop_event=None, clock=None, sleeper=None
    ) -> None:
        interval = float(interval_seconds or self.interval_seconds)
        now = clock or self.clock
        sleep = sleeper or self.sleeper
        while stop_event is None or not stop_event.is_set():
            started = now()
            try:
                self.scan_once()
            except Exception as exc:
                self._halt(f"position_monitor_scan_failed:{exc}")
            elapsed = max(0.0, now() - started)
            if stop_event is None:
                sleep(max(0.0, interval - elapsed))
            else:
                stop_event.wait(max(0.0, interval - elapsed))
