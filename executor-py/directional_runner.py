"""Dependency-injected scan/risk/size/execute orchestration for Directional Trading v1."""

from dataclasses import dataclass
import math
from typing import Any, Dict, List, Mapping, Sequence

from directional_position_sizer import size_directional_position
from directional_regime import DirectionalAction
from directional_risk import calculate_risk_budget


@dataclass(frozen=True)
class DirectionalRiskSnapshot:
    directional_equity_usdt: float
    daily_remaining_usdt: float
    portfolio_remaining_usdt: float
    remaining_allocation_usdt: float


@dataclass(frozen=True)
class DirectionalMarketConstraints:
    cost_per_unit_usdt: float
    contract_multiplier: float
    quantity_step: float
    minimum_quantity: float
    minimum_notional_usdt: float


@dataclass(frozen=True)
class DirectionalRunnerConfig:
    risk_pct: float
    max_trade_risk_usdt: float

    def __post_init__(self):
        if not math.isfinite(self.risk_pct) or not 0 < self.risk_pct <= 1:
            raise ValueError("directional risk_pct must be finite and in (0, 1]")
        if not math.isfinite(self.max_trade_risk_usdt) or self.max_trade_risk_usdt <= 0:
            raise ValueError("max_trade_risk_usdt must be finite and > 0")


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
    ):
        self.symbols = tuple(dict.fromkeys(str(s).strip() for s in symbols if str(s).strip()))
        if not self.symbols:
            raise ValueError("at least one directional symbol is required")
        self.config = config
        self.components = dict(components)
        self.risk_snapshot_provider = risk_snapshot_provider
        self.constraints_provider = constraints_provider
        self.redis = redis_client
        for action in (DirectionalAction.SPOT_LONG, DirectionalAction.FUTURES_SHORT):
            if action not in self.components:
                raise ValueError(f"missing execution components for {action.value}")

    def _entries_halted(self) -> bool:
        value = self.redis.get("core:kill_switch")
        if isinstance(value, bytes):
            value = value.decode("utf-8")
        return str(value or "").strip().lower() in ("true", "1", "yes", "on")

    def scan_once(self) -> List[Any]:
        if self._entries_halted():
            return []
        results = []
        for symbol in self.symbols:
            # The regime provider is shared: strategy direction comes from 4H/1H/15M,
            # never from the 5M execution optimizer.
            spot_provider = self.components[DirectionalAction.SPOT_LONG]["market_data_provider"]
            evaluation = spot_provider.evaluate(symbol)
            signal = evaluation.signal
            if signal is None or signal.action == DirectionalAction.NO_ENTRY:
                continue
            if signal.action not in (DirectionalAction.SPOT_LONG, DirectionalAction.FUTURES_SHORT):
                continue
            component = self.components[signal.action]
            exchange_name = component["exchange_name"]
            market_type = component["market_type"]
            side = "BUY" if signal.action == DirectionalAction.SPOT_LONG else "SELL"

            snapshot = self.risk_snapshot_provider.snapshot(exchange_name, symbol)
            budget = calculate_risk_budget(
                snapshot.directional_equity_usdt,
                self.config.risk_pct,
                self.config.max_trade_risk_usdt,
                snapshot.daily_remaining_usdt,
                snapshot.portfolio_remaining_usdt,
            )
            constraints = self.constraints_provider.constraints(exchange_name, symbol, market_type)
            size = size_directional_position(
                entry_price=signal.entry_price,
                stop_price=signal.initial_stop,
                risk_budget_usdt=budget.trade_risk_usdt,
                cost_per_unit_usdt=constraints.cost_per_unit_usdt,
                contract_multiplier=constraints.contract_multiplier,
                quantity_step=constraints.quantity_step,
                minimum_quantity=constraints.minimum_quantity,
                minimum_notional_usdt=constraints.minimum_notional_usdt,
                remaining_allocation_usdt=snapshot.remaining_allocation_usdt,
            )
            execution = component["execution_optimizer"].plan(
                symbol, side, size.quantity, signal.entry_price
            )
            if not execution.plan.accepted:
                continue
            result = component["order_executor"].execute(
                signal=signal,
                exchange=exchange_name,
                symbol=symbol,
                quantity=size.quantity,
                group_budget_usdt=budget.trade_risk_usdt,
                risk_amount_usdt=size.estimated_risk_usdt,
                notional_usdt=size.notional_usdt,
                execution_plan=execution.plan,
            )
            results.append(result)
            if self._entries_halted():
                break
        return results
