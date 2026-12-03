"""Dependency-injected scan/risk/size/execute orchestration for Directional Trading v1."""

from dataclasses import dataclass
import math
from typing import Any, Dict, List, Mapping, Optional, Sequence

from directional_position_sizer import PositionSizingRejected, size_directional_position
from directional_regime import DirectionalAction
from directional_risk import calculate_risk_budget


@dataclass(frozen=True)
class DirectionalRiskSnapshot:
    directional_equity_usdt: float
    daily_remaining_usdt: float
    portfolio_remaining_usdt: float
    remaining_allocation_usdt: float
    venue_available_usdt: Optional[float] = None


@dataclass(frozen=True)
class DirectionalMarketConstraints:
    cost_per_unit_usdt: float
    contract_multiplier: float
    quantity_step: float
    minimum_quantity: float
    minimum_notional_usdt: float
    base_quantity_step: float = None
    base_minimum_quantity: float = None
    price_tick_size: float = None


@dataclass(frozen=True)
class DirectionalRunnerConfig:
    risk_pct: float
    max_trade_risk_usdt: float
    futures_margin_buffer_pct: float = 10.0

    def __post_init__(self):
        if not math.isfinite(self.risk_pct) or not 0 < self.risk_pct <= 1:
            raise ValueError("directional risk_pct must be finite and in (0, 1]")
        if not math.isfinite(self.max_trade_risk_usdt) or self.max_trade_risk_usdt <= 0:
            raise ValueError("max_trade_risk_usdt must be finite and > 0")
        if not math.isfinite(self.futures_margin_buffer_pct) or not 0 < self.futures_margin_buffer_pct <= 100:
            raise ValueError("futures_margin_buffer_pct must be finite and in (0, 100]")


class DirectionalRunner:
    """Runs one scan pass. Exchange-specific dependencies are injected and testable."""

    def __init__(
        self,
        symbols: Sequence[str],
        config: DirectionalRunnerConfig,
        components: Mapping[DirectionalAction, Dict[str, Any]],
        risk_snapshot_provider: Any,
        constraints_provider: Any,
        redis_client: Any,
        symbol_routes: Mapping[str, Mapping[DirectionalAction, str]] = None,
    ):
        self.symbols = tuple(dict.fromkeys(str(s).strip() for s in symbols if str(s).strip()))
        if not self.symbols:
            raise ValueError("at least one directional symbol is required")
        self.config = config
        self.components = dict(components)
        self.risk_snapshot_provider = risk_snapshot_provider
        self.constraints_provider = constraints_provider
        self.redis = redis_client
        self._local_halt_reason = None
        self.symbol_routes = dict(symbol_routes or {})
        for action in (DirectionalAction.SPOT_LONG, DirectionalAction.FUTURES_SHORT):
            if action not in self.components:
                raise ValueError(f"missing execution components for {action.value}")

    def _halt(self, reason: str) -> None:
        self._local_halt_reason = str(reason)
        try:
            current = self.redis.get("core:kill_switch_reason")
            if isinstance(current, bytes):
                current = current.decode("utf-8")
            if not current or str(current).startswith("auto:directional_runner:"):
                self.redis.set("core:kill_switch_reason", f"auto:directional_runner:{reason}")
            self.redis.set("core:kill_switch", "true")
        except Exception:
            # Local fail-closed state remains active even if Redis is unavailable.
            return

    def _entries_halted(self) -> bool:
        if self._local_halt_reason is not None:
            return True
        try:
            value = self.redis.get("core:kill_switch")
        except Exception:
            self._local_halt_reason = "redis_unavailable"
            return True
        if isinstance(value, bytes):
            value = value.decode("utf-8")
        return str(value or "").strip().lower() in ("true", "1", "yes", "on")

    def run_forever(
        self, interval_seconds: float = 900.0, stop_event=None, clock=None, sleeper=None
    ) -> None:
        import time
        if interval_seconds <= 0:
            raise ValueError("directional scan interval must be > 0")
        now = clock or time.time
        sleep = sleeper or time.sleep
        while stop_event is None or not stop_event.is_set():
            started = now()
            try:
                self.scan_once()
            except Exception as exc:
                self._halt(str(exc))
            elapsed = max(0.0, now() - started)
            if stop_event is None:
                sleep(max(0.0, interval_seconds - elapsed))
            else:
                stop_event.wait(max(0.0, interval_seconds - elapsed))

    def scan_once(self) -> List[Any]:
        if self._entries_halted():
            return []
        results = []
        for symbol in self.symbols:
            routes = self.symbol_routes.get(symbol, {})
            spot_symbol = routes.get(DirectionalAction.SPOT_LONG, symbol)
            spot_component = self.components[DirectionalAction.SPOT_LONG]
            # The 4H/1H/15M signal is evaluated from the corresponding market;
            # 5M is used only by the execution optimizer.
            spot_evaluation = spot_component["market_data_provider"].evaluate(spot_symbol)
            signal = spot_evaluation.signal
            if signal is None or signal.action == DirectionalAction.NO_ENTRY:
                continue
            if signal.action == DirectionalAction.SPOT_LONG:
                component = spot_component
                route_symbol = spot_symbol
            elif signal.action == DirectionalAction.FUTURES_SHORT:
                component = self.components[DirectionalAction.FUTURES_SHORT]
                route_symbol = routes.get(DirectionalAction.FUTURES_SHORT, symbol)
                futures_evaluation = component["market_data_provider"].evaluate(route_symbol)
                if (
                    futures_evaluation.signal is None
                    or futures_evaluation.signal.action != DirectionalAction.FUTURES_SHORT
                ):
                    continue
                signal = futures_evaluation.signal
            else:
                continue
            exchange_name = component["exchange_name"]
            market_type = component["market_type"]
            side = "BUY" if signal.action == DirectionalAction.SPOT_LONG else "SELL"

            snapshot = self.risk_snapshot_provider.snapshot(exchange_name, route_symbol, market_type)
            budget = calculate_risk_budget(
                snapshot.directional_equity_usdt,
                self.config.risk_pct,
                self.config.max_trade_risk_usdt,
                snapshot.daily_remaining_usdt,
                snapshot.portfolio_remaining_usdt,
            )
            remaining_allocation_usdt = snapshot.remaining_allocation_usdt
            if signal.action == DirectionalAction.FUTURES_SHORT:
                collateral = snapshot.venue_available_usdt
                if isinstance(collateral, bool) or not isinstance(collateral, (int, float)) or not math.isfinite(collateral) or collateral < 0:
                    self._halt("futures_collateral_unavailable_or_invalid")
                    break
                # Conservative 1x initial-margin floor plus configured headroom.
                # This does not assert the exchange's actual leverage/margin tier.
                margin_limited_notional = float(collateral) / (1.0 + self.config.futures_margin_buffer_pct / 100.0)
                remaining_allocation_usdt = min(float(remaining_allocation_usdt), margin_limited_notional)
            if budget.trade_risk_usdt <= 0 or remaining_allocation_usdt <= 0:
                continue
            constraints = self.constraints_provider.constraints(
                exchange_name, route_symbol, market_type, signal.entry_price
            )
            try:
                size = size_directional_position(
                    entry_price=signal.entry_price,
                    stop_price=signal.initial_stop,
                    risk_budget_usdt=budget.trade_risk_usdt,
                    cost_per_unit_usdt=constraints.cost_per_unit_usdt,
                    contract_multiplier=constraints.contract_multiplier,
                    quantity_step=constraints.quantity_step,
                    minimum_quantity=constraints.minimum_quantity,
                    minimum_notional_usdt=constraints.minimum_notional_usdt,
                    remaining_allocation_usdt=remaining_allocation_usdt,
                )
            except PositionSizingRejected:
                continue
            execution = component["execution_optimizer"].plan(
                route_symbol, side, size.quantity, signal.entry_price
            )
            if not execution.plan.accepted:
                continue
            signal_timestamp = getattr(signal, "signal_timestamp_ms", None)
            if (
                signal_timestamp is None
                or not math.isfinite(float(signal_timestamp))
                or float(signal_timestamp) <= 0
            ):
                self._halt("directional_signal_timestamp_missing_or_invalid")
                break
            signal_id = (
                f"directional_v1:{exchange_name}:{market_type}:{route_symbol}:"
                f"{signal.action.value}:{int(signal_timestamp)}"
            )
            result = component["order_executor"].execute(
                signal=signal,
                exchange=exchange_name,
                symbol=route_symbol,
                quantity=size.quantity * constraints.contract_multiplier,
                group_budget_usdt=budget.trade_risk_usdt,
                risk_amount_usdt=size.estimated_risk_usdt,
                notional_usdt=size.notional_usdt,
                execution_plan=execution.plan,
                signal_id=signal_id,
            )
            results.append(result)
            if self._entries_halted():
                break
        return results
