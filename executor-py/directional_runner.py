"""Dependency-injected scan/risk/size/execute orchestration for Directional Trading v1."""

from dataclasses import dataclass
import json
import logging
import math
import os
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence

from directional_position_sizer import PositionSizingRejected, size_directional_position
from directional_regime import DirectionalAction
from directional_risk import calculate_risk_budget

logger = logging.getLogger(__name__)

HEDGE_UNIVERSE_MAX_MARKETS = 1000
HEDGE_UNIVERSE_MAX_BYTES = 8 * 1024 * 1024
# The Go scanner republishes the Hedge universe every 60-80s, so a 90s ceiling
# rejected most snapshots and stalled every directional evaluation.
HEDGE_UNIVERSE_MAX_AGE_MS = int(os.getenv("DIRECTIONAL_UNIVERSE_MAX_AGE_MS", "180000"))
HEDGE_UNIVERSE_FUTURE_SKEW_MS = 5_000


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


def _directional_signal_id(action: DirectionalAction, symbol: str, timestamp_ms: int) -> str:
    """Return one strategy signal identity shared by every candidate venue."""
    base_asset = str(symbol).split("/", 1)[0].split(":", 1)[0].strip().upper()
    if not base_asset:
        raise ValueError("directional signal identity requires a base asset")
    return f"directional_v1:{action.value.lower()}:{base_asset}:{int(timestamp_ms)}"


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
        spot_candidates: Sequence[Mapping[str, Any]] = None,
        futures_candidates: Sequence[Mapping[str, Any]] = None,
        universe_mode: str = "hedge_shared",
        clock_ms=None,
    ):
        self.symbols = tuple(dict.fromkeys(str(s).strip() for s in symbols if str(s).strip()))
        self.universe_mode = str(universe_mode).strip().lower()
        if self.universe_mode not in ("configured", "hedge_shared"):
            raise ValueError("universe_mode must be configured or hedge_shared")
        if not self.symbols and self.universe_mode == "configured":
            raise ValueError("at least one directional symbol is required")
        self.config = config
        self.components = dict(components)
        self.risk_snapshot_provider = risk_snapshot_provider
        self.constraints_provider = constraints_provider
        self.redis = redis_client
        self.clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        self._local_halt_reason = None
        self.symbol_routes = dict(symbol_routes or {})
        self.spot_candidates = tuple(dict(item) for item in (spot_candidates or ()))
        self.futures_candidates = tuple(dict(item) for item in (futures_candidates or ()))
        for action in (DirectionalAction.SPOT_LONG, DirectionalAction.FUTURES_SHORT):
            if action not in self.components:
                raise ValueError(f"missing execution components for {action.value}")

    def _active_universe(self):
        """Resolve trade symbols from the current Hedge-shared snapshot pool."""
        if self.universe_mode != "hedge_shared":
            return [(symbol, self.symbol_routes.get(symbol, {})) for symbol in self.symbols]
        raw = self.redis.get("directional:opportunities:active")
        if raw is None:
            return []
        if isinstance(raw, bytes):
            raw_bytes = raw
            try:
                raw = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                logger.warning("Directional Hedge-shared universe snapshot is not UTF-8: %s", exc)
                return []
        elif isinstance(raw, str):
            raw_bytes = raw.encode("utf-8")
        else:
            logger.warning("Directional Hedge-shared universe snapshot has an invalid Redis value type")
            return []
        if len(raw_bytes) > HEDGE_UNIVERSE_MAX_BYTES:
            logger.warning(
                "Directional Hedge-shared universe exceeds payload limit: bytes=%s limit=%s",
                len(raw_bytes), HEDGE_UNIVERSE_MAX_BYTES,
            )
            return []
        try:
            snapshot = json.loads(raw)
        except (TypeError, ValueError, UnicodeDecodeError) as exc:
            logger.warning("Directional Hedge-shared universe snapshot is invalid: %s", exc)
            return []
        if (
            not isinstance(snapshot, dict)
            or snapshot.get("schema_version") != "directional.universe.v1"
            or snapshot.get("status") != "ready"
            or not isinstance(snapshot.get("assets"), dict)
            or not isinstance(snapshot.get("generated_at_ms"), int)
            or isinstance(snapshot.get("generated_at_ms"), bool)
            or snapshot.get("generated_at_ms", 0) <= 0
            or not isinstance(snapshot.get("version"), int)
            or isinstance(snapshot.get("version"), bool)
            or snapshot.get("version", 0) <= 0
            or not isinstance(snapshot.get("market_count"), int)
            or isinstance(snapshot.get("market_count"), bool)
            or snapshot.get("market_count", -1) < 0
            or snapshot.get("market_count", 0) > HEDGE_UNIVERSE_MAX_MARKETS
        ):
            logger.warning("Directional Hedge-shared universe snapshot has an unsupported, incomplete, or oversized envelope")
            return []

        now_ms = int(self.clock_ms())
        generated_at_ms = snapshot["generated_at_ms"]
        age_ms = now_ms - generated_at_ms
        if age_ms < -HEDGE_UNIVERSE_FUTURE_SKEW_MS or age_ms > HEDGE_UNIVERSE_MAX_AGE_MS:
            logger.warning(
                "Directional Hedge-shared universe snapshot is stale or future-dated: age_ms=%s limit_ms=%s",
                age_ms, HEDGE_UNIVERSE_MAX_AGE_MS,
            )
            return []

        opportunities = []
        for asset, markets in snapshot["assets"].items():
            if not isinstance(asset, str) or not asset or not isinstance(markets, list) or not markets:
                logger.warning("Directional Hedge-shared universe contains an invalid asset group")
                return []
            for market in markets:
                if not isinstance(market, dict) or market.get("schema_version") != "directional.v1":
                    logger.warning("Directional Hedge-shared universe contains an invalid market record")
                    return []
                market_symbol = str(market.get("symbol") or "").strip()
                market_base, separator, quote = market_symbol.partition("/")
                if not separator or not market_base or not quote or market_base.upper() != asset.upper():
                    logger.warning(
                        "Directional Hedge-shared universe market/base mismatch: group=%s symbol=%s",
                        asset, market_symbol,
                    )
                    return []
                opportunities.append(market)
        if len(opportunities) != snapshot["market_count"]:
            logger.warning(
                "Directional Hedge-shared universe market count mismatch: metadata=%s actual=%s",
                snapshot["market_count"], len(opportunities),
            )
            return []

        routes_by_base = {}
        for opportunity in opportunities:
            if not isinstance(opportunity, dict) or opportunity.get("schema_version") != "directional.v1":
                continue
            symbol = str(opportunity.get("symbol") or "").strip()
            base, separator, quote = symbol.partition("/")
            if not separator or not base or not quote:
                continue
            # Hedge is the authority for venue eligibility. Do not repeat its
            # minimum-venue check here; retain each selected market snapshot.
            base_symbol = f"{base}/{quote.split(':', 1)[0]}"
            market_type = str(opportunity.get("market_type") or "").lower()
            if market_type == "spot":
                action, route_symbol = DirectionalAction.SPOT_LONG, symbol
            elif market_type in ("linear_perp", "linear_perpetual"):
                action, route_symbol = DirectionalAction.FUTURES_SHORT, symbol
            else:
                continue
            routes = routes_by_base.setdefault(base_symbol, {})
            previous = routes.get(action)
            if previous is not None and previous != route_symbol:
                logger.warning("Conflicting Hedge-shared symbols for %s %s", base_symbol, action.value)
                routes.pop(action, None)
                continue
            routes[action] = route_symbol

        return [
            (symbol, routes_by_base[symbol])
            for symbol in sorted(routes_by_base)
        ]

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

    def _spot_candidate(self, base_symbol: str, fallback_symbol: str, component: Mapping[str, Any], signal: Any):
        route_symbol = component.get("symbol_routes", {}).get(base_symbol, fallback_symbol)
        if signal is None or signal.action != DirectionalAction.SPOT_LONG:
            return None
        exchange_name = str(component["exchange_name"])
        snapshot = self.risk_snapshot_provider.snapshot(exchange_name, route_symbol, "spot")
        budget = calculate_risk_budget(
            snapshot.directional_equity_usdt, self.config.risk_pct,
            self.config.max_trade_risk_usdt, snapshot.daily_remaining_usdt,
            snapshot.portfolio_remaining_usdt,
        )
        if budget.trade_risk_usdt <= 0 or snapshot.remaining_allocation_usdt <= 0:
            self._count("spot_rejected_budget")
            return None
        constraints = self.constraints_provider.constraints(
            exchange_name, route_symbol, "spot", signal.entry_price
        )
        try:
            size = size_directional_position(
                entry_price=signal.entry_price, stop_price=signal.initial_stop,
                risk_budget_usdt=budget.trade_risk_usdt,
                cost_per_unit_usdt=constraints.cost_per_unit_usdt,
                contract_multiplier=constraints.contract_multiplier,
                quantity_step=constraints.quantity_step,
                minimum_quantity=constraints.minimum_quantity,
                minimum_notional_usdt=constraints.minimum_notional_usdt,
                remaining_allocation_usdt=snapshot.remaining_allocation_usdt,
            )
        except PositionSizingRejected:
            self._count("spot_rejected_sizing")
            return None
        execution = component["execution_optimizer"].plan(
            route_symbol, "BUY", size.quantity, signal.entry_price
        )
        if not execution.plan.accepted:
            self._count("spot_rejected_execution_plan")
            return None
        timestamp = getattr(signal, "signal_timestamp_ms", None)
        if timestamp is None or not math.isfinite(float(timestamp)) or float(timestamp) <= 0:
            self._halt("directional_signal_timestamp_missing_or_invalid")
            return None
        spread_pct = float(getattr(execution, "spread_pct", 0.0) or 0.0)
        slippage_pct = float(getattr(execution, "estimated_slippage_pct", 0.0) or 0.0)
        depth_quote = float(getattr(execution, "available_depth_quote_usdt", 0.0) or 0.0)
        estimated_cost_pct = (
            float(constraints.cost_per_unit_usdt) / float(signal.entry_price) * 100.0
            + spread_pct + slippage_pct
        )
        if not all(math.isfinite(v) and v >= 0 for v in (
            estimated_cost_pct, spread_pct, slippage_pct, depth_quote
        )):
            return None
        return {
            "component": component, "exchange": exchange_name, "symbol": route_symbol,
            "signal": signal, "budget": budget, "constraints": constraints,
            "size": size, "execution": execution,
            "score": (estimated_cost_pct, -depth_quote, exchange_name),
        }

    def _execute_spot_candidate(self, candidate: Mapping[str, Any]):
        signal = candidate["signal"]
        exchange_name = candidate["exchange"]
        route_symbol = candidate["symbol"]
        timestamp = int(signal.signal_timestamp_ms)
        signal_id = _directional_signal_id(signal.action, route_symbol, timestamp)
        execution_plan = candidate["execution"].plan
        preflight_optimizer = candidate["component"].get("execution_preflight_optimizer")
        if preflight_optimizer is not None:
            preflight = preflight_optimizer.plan(
                route_symbol, "BUY", candidate["size"].quantity, signal.entry_price
            )
            if not preflight.plan.accepted:
                return None
            execution_plan = preflight.plan
        return candidate["component"]["order_executor"].execute(
            signal=signal, exchange=exchange_name, symbol=route_symbol,
            quantity=candidate["size"].quantity * candidate["constraints"].contract_multiplier,
            group_budget_usdt=candidate["budget"].trade_risk_usdt,
            risk_amount_usdt=candidate["size"].estimated_risk_usdt,
            notional_usdt=candidate["size"].notional_usdt,
            execution_plan=execution_plan, signal_id=signal_id,
        )

    def _futures_candidate(
        self, base_symbol: str, fallback_symbol: str,
        component: Mapping[str, Any], signal: Any,
    ):
        route_symbol = component.get("symbol_routes", {}).get(base_symbol, fallback_symbol)
        if signal is None or signal.action != DirectionalAction.FUTURES_SHORT:
            return None
        exchange_name = str(component["exchange_name"])
        market_type = str(component["market_type"])
        snapshot = self.risk_snapshot_provider.snapshot(
            exchange_name, route_symbol, market_type
        )
        collateral = snapshot.venue_available_usdt
        if (
            isinstance(collateral, bool) or not isinstance(collateral, (int, float))
            or not math.isfinite(collateral) or collateral < 0
        ):
            return None
        budget = calculate_risk_budget(
            snapshot.directional_equity_usdt, self.config.risk_pct,
            self.config.max_trade_risk_usdt, snapshot.daily_remaining_usdt,
            snapshot.portfolio_remaining_usdt,
        )
        margin_notional = float(collateral) / (
            1.0 + self.config.futures_margin_buffer_pct / 100.0
        )
        allocation = min(float(snapshot.remaining_allocation_usdt), margin_notional)
        if budget.trade_risk_usdt <= 0 or allocation <= 0:
            return None
        constraints = self.constraints_provider.constraints(
            exchange_name, route_symbol, market_type, signal.entry_price
        )
        try:
            size = size_directional_position(
                entry_price=signal.entry_price, stop_price=signal.initial_stop,
                risk_budget_usdt=budget.trade_risk_usdt,
                cost_per_unit_usdt=constraints.cost_per_unit_usdt,
                contract_multiplier=constraints.contract_multiplier,
                quantity_step=constraints.quantity_step,
                minimum_quantity=constraints.minimum_quantity,
                minimum_notional_usdt=constraints.minimum_notional_usdt,
                remaining_allocation_usdt=allocation,
            )
        except PositionSizingRejected:
            self._count("futures_rejected_sizing")
            return None
        execution = component["execution_optimizer"].plan(
            route_symbol, "SELL", size.quantity, signal.entry_price
        )
        if not execution.plan.accepted:
            self._count("futures_rejected_execution_plan")
            return None
        timestamp = getattr(signal, "signal_timestamp_ms", None)
        if timestamp is None or not math.isfinite(float(timestamp)) or float(timestamp) <= 0:
            self._halt("directional_signal_timestamp_missing_or_invalid")
            return None
        spread_pct = float(getattr(execution, "spread_pct", 0.0) or 0.0)
        slippage_pct = float(getattr(execution, "estimated_slippage_pct", 0.0) or 0.0)
        depth_quote = float(getattr(execution, "available_depth_quote_usdt", 0.0) or 0.0)
        estimated_cost_pct = (
            float(constraints.cost_per_unit_usdt) / float(signal.entry_price) * 100.0
            + spread_pct + slippage_pct
        )
        estimated_price = float(
            getattr(execution, "estimated_execution_price", 0.0)
            or signal.entry_price
        )
        if not all(math.isfinite(value) and value >= 0 for value in (
            estimated_cost_pct, spread_pct, slippage_pct, depth_quote,
        )) or not math.isfinite(estimated_price) or estimated_price <= 0:
            return None
        return {
            "component": component, "exchange": exchange_name, "symbol": route_symbol,
            "market_type": market_type, "signal": signal, "budget": budget,
            "constraints": constraints, "size": size, "execution": execution,
            "score": (estimated_cost_pct, -depth_quote, -estimated_price, exchange_name),
        }

    def _execute_futures_candidate(self, candidate: Mapping[str, Any]):
        signal = candidate["signal"]
        component = candidate["component"]
        route_symbol = candidate["symbol"]
        exchange_name = candidate["exchange"]
        market_type = candidate["market_type"]
        execution_plan = candidate["execution"].plan
        preflight_optimizer = component.get("execution_preflight_optimizer")
        if preflight_optimizer is not None:
            preflight = preflight_optimizer.plan(
                route_symbol, "SELL", candidate["size"].quantity, signal.entry_price
            )
            if not preflight.plan.accepted:
                return None
            execution_plan = preflight.plan
        timestamp = int(signal.signal_timestamp_ms)
        signal_id = _directional_signal_id(signal.action, route_symbol, timestamp)
        return component["order_executor"].execute(
            signal=signal, exchange=exchange_name, symbol=route_symbol,
            quantity=candidate["size"].quantity * candidate["constraints"].contract_multiplier,
            group_budget_usdt=candidate["budget"].trade_risk_usdt,
            risk_amount_usdt=candidate["size"].estimated_risk_usdt,
            notional_usdt=candidate["size"].notional_usdt,
            execution_plan=execution_plan, signal_id=signal_id,
        )

    def _count(self, field: str, delta: int = 1) -> None:
        """Best-effort scan diagnostics; never let metrics break trading."""
        try:
            self.redis.hincrby("directional:executor:metrics", field, delta)
        except Exception:
            pass

    def scan_once(self) -> List[Any]:
        if self._entries_halted():
            self._count("halted")
            return []
        results = []
        universe = self._active_universe()
        self._count("scans")
        self._count("universe_symbols", len(universe))
        for symbol, routes in universe:
            spot_symbol = routes.get(DirectionalAction.SPOT_LONG, symbol)
            components = self.spot_candidates or (self.components[DirectionalAction.SPOT_LONG],)
            eligible = []
            spot_signal_seen = False
            for component in components:
                route_symbol = component.get("symbol_routes", {}).get(symbol, spot_symbol)
                try:
                    spot_signal = component["market_data_provider"].evaluate(route_symbol).signal
                    if spot_signal is not None and spot_signal.action == DirectionalAction.SPOT_LONG:
                        spot_signal_seen = True
                    candidate = self._spot_candidate(symbol, spot_symbol, component, spot_signal)
                except Exception as exc:
                    logger.warning("Directional Spot candidate evaluation failed for %s on %s: %s",
                                   route_symbol, component.get("exchange_name"), exc)
                    continue
                if candidate is not None:
                    eligible.append(candidate)
                if self._entries_halted():
                    break
            if self._entries_halted():
                break
            if len(eligible) < 2:
                self._count("spot_insufficient_venues")
            if len(eligible) >= 2:
                newest_timestamp = max(int(item["signal"].signal_timestamp_ms) for item in eligible)
                eligible = [item for item in eligible if int(item["signal"].signal_timestamp_ms) == newest_timestamp]
                if len(eligible) < 2:
                    continue
                execution_prices = [
                    float(getattr(item["execution"], "estimated_execution_price", 0.0) or item["signal"].entry_price)
                    for item in eligible
                ]
                reference_price = min(execution_prices)
                for item, execution_price in zip(eligible, execution_prices):
                    price_premium_pct = max(0.0, (execution_price / reference_price - 1.0) * 100.0)
                    item["score"] = (
                        item["score"][0] + price_premium_pct,
                        item["score"][1],
                        item["score"][2],
                    )
                selected = min(eligible, key=lambda item: item["score"])
                execution_result = self._execute_spot_candidate(selected)
                if execution_result is not None:
                    results.append(execution_result)
                if self._entries_halted():
                    break
                continue
            if spot_signal_seen:
                # A bullish signal rejected by all Spot venues must not
                # turn into an opposite Futures entry on another venue.
                continue

            components = self.futures_candidates or (
                self.components[DirectionalAction.FUTURES_SHORT],
            )
            futures_eligible = []
            base = symbol.split("/", 1)[0]
            futures_symbol = routes.get(
                DirectionalAction.FUTURES_SHORT, f"{base}/USDT:USDT"
            )
            for component in components:
                route_symbol = component.get("symbol_routes", {}).get(symbol, futures_symbol)
                try:
                    signal = component["market_data_provider"].evaluate(route_symbol).signal
                    candidate = self._futures_candidate(
                        symbol, futures_symbol, component, signal
                    )
                except Exception as exc:
                    logger.warning("Directional Futures candidate evaluation failed for %s on %s: %s",
                                   route_symbol, component.get("exchange_name"), exc)
                    continue
                if candidate is not None:
                    futures_eligible.append(candidate)
                if self._entries_halted():
                    break
            if self._entries_halted():
                break
            if len(futures_eligible) < 2:
                self._count("futures_insufficient_venues")
                continue
            newest_timestamp = max(
                int(item["signal"].signal_timestamp_ms) for item in futures_eligible
            )
            futures_eligible = [
                item for item in futures_eligible
                if int(item["signal"].signal_timestamp_ms) == newest_timestamp
            ]
            if len(futures_eligible) < 2:
                continue
            selected = min(futures_eligible, key=lambda item: item["score"])
            execution_result = self._execute_futures_candidate(selected)
            if execution_result is not None:
                results.append(execution_result)
            if self._entries_halted():
                break

        return results
