"""Dependency-injected scan/risk/size/execute orchestration for Directional Trading v1."""

from dataclasses import dataclass
import json
import logging
import math
import os
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from directional_position_sizer import PositionSizingRejected, size_directional_position
from directional_protection import protection_supported
from directional_universe import resolve_active_universe
from directional_runner_types import (
    DirectionalMarketConstraints,
    DirectionalRiskSnapshot,
    DirectionalRunnerConfig,
    directional_signal_id as _directional_signal_id,
)
from directional_regime import DirectionalAction
from directional_risk import calculate_risk_budget

logger = logging.getLogger(__name__)

HEDGE_UNIVERSE_MAX_MARKETS = 1000
HEDGE_UNIVERSE_MAX_BYTES = 8 * 1024 * 1024
# The Go scanner republishes the Hedge universe every 60-80s, so a 90s ceiling
# rejected most snapshots and stalled every directional evaluation.
HEDGE_UNIVERSE_MAX_AGE_MS = int(os.getenv("DIRECTIONAL_UNIVERSE_MAX_AGE_MS", "180000"))
HEDGE_UNIVERSE_FUTURE_SKEW_MS = 5_000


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
        entry_gate: Any = None,
    ):
        self.symbols = tuple(dict.fromkeys(str(s).strip() for s in symbols if str(s).strip()))
        # Optional durable throttle checked only when a signal is already
        # confirmed, so an expensive history read never runs on plain scans.
        self.entry_gate = entry_gate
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
        # Only Redis-unavailability is tracked locally; it clears on the next
        # successful read so a recovered Redis resumes entries.
        self._local_halt_reason = None
        self.symbol_routes = dict(symbol_routes or {})
        self.spot_candidates = tuple(dict(item) for item in (spot_candidates or ()))
        self.futures_candidates = tuple(dict(item) for item in (futures_candidates or ()))
        for action in (DirectionalAction.SPOT_LONG, DirectionalAction.FUTURES_SHORT):
            if action not in self.components:
                raise ValueError(f"missing execution components for {action.value}")

    def _active_universe(self):
        return resolve_active_universe(
            self.redis, self.universe_mode, self.symbols, self.symbol_routes,
            clock_ms=self.clock_ms,
        )
    def _entries_halted(self) -> bool:
        try:
            value = self.redis.get("core:kill_switch")
            self._local_halt_reason = None
        except Exception:
            # Fail closed while Redis is unreachable, but retry next cycle
            # instead of staying halted after Redis recovers.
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
                # A scan-cycle failure means "no orders this cycle". Killing
                # entries process-wide turned one bad snapshot into a
                # permanent halt, and directional-only mode has no watchdog
                # to clear it.
                self._count("scan_errors")
                logger.exception("Directional scan failed closed for this cycle: %s", exc)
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
            reason = str(getattr(execution.plan, "reason", "unknown"))[:60]
            self._count("spot_rejected_execution_plan:" + reason)
            return None
        timestamp = getattr(signal, "signal_timestamp_ms", None)
        if timestamp is None or not math.isfinite(float(timestamp)) or float(timestamp) <= 0:
            self._count("rejected_signal_timestamp_invalid")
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
                reason = str(getattr(preflight.plan, "reason", "unknown"))[:60]
                if reason.startswith("execution_data_unavailable"):
                    # The preflight only re-reads live venue data; the candidate
                    # already passed the identical spread, slippage, depth and
                    # chase guards on the shared snapshot. A transient venue
                    # data error (for example MEXC rate-limit code 510) must
                    # not drop an otherwise executable entry, so keep the
                    # already-validated plan and record the fallback.
                    self._count("spot_preflight_data_unavailable_fallback")
                    self._count("spot_preflight_data_unavailable_fallback:" + reason)
                else:
                    self._count("spot_rejected_preflight")
                    self._count("spot_rejected_preflight:" + reason)
                    return None
            else:
                self._count("spot_preflight_accepted")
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
            reason = str(getattr(execution.plan, "reason", "unknown"))[:60]
            self._count("futures_rejected_execution_plan:" + reason)
            return None
        timestamp = getattr(signal, "signal_timestamp_ms", None)
        if timestamp is None or not math.isfinite(float(timestamp)) or float(timestamp) <= 0:
            self._count("rejected_signal_timestamp_invalid")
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
                reason = str(getattr(preflight.plan, "reason", "unknown"))[:60]
                if reason.startswith("execution_data_unavailable"):
                    # Same rule as spot: a transient read failure keeps the
                    # plan that already passed every guard on the shared
                    # snapshot, while hard rejects below still block.
                    self._count("futures_preflight_data_unavailable_fallback")
                    self._count("futures_preflight_data_unavailable_fallback:" + reason)
                else:
                    self._count("futures_rejected_preflight")
                    self._count("futures_rejected_preflight:" + reason)
                    return None
            else:
                self._count("futures_preflight_accepted")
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

    def _evaluation_timestamp(self, signal: Any) -> Optional[int]:
        """Return the durable signal-candle timestamp, or None when invalid.

        The timestamp is the signal identity used for durable deduplication, so
        a candidate without one cannot be executed. It is rejected on its own;
        it does not halt every other symbol.
        """
        timestamp = getattr(signal, "signal_timestamp_ms", None)
        if timestamp is None or not math.isfinite(float(timestamp)) or float(timestamp) <= 0:
            self._count("rejected_signal_timestamp_invalid")
            return None
        return int(timestamp)

    def _newest_synchronized(self, confirmed: list, min_venues: int = 2) -> list:
        """Keep the newest signal candle confirmed by enough venues.

        A venue whose snapshot is one candle behind must not invalidate a
        candle that two other venues already confirmed, so pick the newest
        timestamp group that still reaches ``min_venues``.
        """
        groups: dict = {}
        for item in confirmed:
            timestamp = self._evaluation_timestamp(item[2])
            if timestamp is not None:
                groups.setdefault(timestamp, []).append(item)
        for timestamp in sorted(groups, reverse=True):
            if len(groups[timestamp]) >= min_venues:
                return groups[timestamp]
        return []

    def _count(self, field: str, delta: int = 1) -> None:
        """Best-effort scan diagnostics; never let metrics break trading."""
        try:
            self.redis.hincrby("directional:executor:metrics", field, delta)
        except Exception:
            pass

    def _entry_gate_allows(self, base_symbol: str) -> Tuple[bool, str]:
        """Return (allowed, reason); fail closed if the throttle cannot read state."""
        if self.entry_gate is None:
            return True, "entry_gate_disabled"
        try:
            decision = self.entry_gate.check(base_symbol)
            return bool(decision.allowed), str(decision.reason)
        except Exception as exc:
            logger.warning(
                "Directional entry gate failed for %s: %s", base_symbol, exc
            )
            return False, "entry_gate_error"

    def _record_evaluation(self, exchange: str, symbol: str, action: str, reason: str) -> None:
        """Store the latest Python verdict so Telegram can explain the gate."""
        try:
            key = f"directional:executor:last_eval:{exchange}:{symbol}"
            self.redis.hset(key, mapping={"action": action, "reason": reason})
            self.redis.expire(key, 600)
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
            # Cross-venue confirmation is a *signal* contract. Sizing, balance,
            # and execution-plan rejection must not erase a venue's signal, or
            # one under-funded venue silently blocks an otherwise confirmed
            # entry on a healthy venue.
            spot_confirmed = []
            spot_signal_seen = False
            for component in components:
                route_symbol = component.get("symbol_routes", {}).get(symbol, spot_symbol)
                if not protection_supported(
                    component.get("protection_adapter"), route_symbol
                ):
                    # The venue cannot hold a trigger stop for this market, so a
                    # Spot LONG here would only enter and be emergency-closed.
                    self._record_evaluation(
                        str(component.get("exchange_name")), route_symbol,
                        "SPOT_LONG", "protection_unsupported",
                    )
                    self._count(
                        f"spot_protection_unsupported:{component.get('exchange_name')}"
                    )
                    continue
                try:
                    evaluation = component["market_data_provider"].evaluate(route_symbol)
                    spot_signal = evaluation.signal
                    eval_reason = str(getattr(evaluation, "reason", "unknown"))
                    self._record_evaluation(
                        str(component.get("exchange_name")), route_symbol, "SPOT_LONG", eval_reason
                    )
                    if spot_signal is None:
                        self._count("spot_no_signal:" + eval_reason[:60])
                    elif spot_signal.action == DirectionalAction.SPOT_LONG:
                        spot_signal_seen = True
                        spot_confirmed.append((component, route_symbol, spot_signal))
                except Exception as exc:
                    logger.warning("Directional Spot candidate evaluation failed for %s on %s: %s",
                                   route_symbol, component.get("exchange_name"), exc)
                if self._entries_halted():
                    break
            if self._entries_halted():
                break
            min_venues = self.config.min_venues
            if len(spot_confirmed) >= min_venues:
                spot_confirmed = self._newest_synchronized(spot_confirmed, min_venues)
                if self._entries_halted():
                    break
            if len(spot_confirmed) < min_venues:
                self._count("spot_insufficient_venues")
                if not spot_signal_seen:
                    self._count("spot_no_signal_any_venue")
            if len(spot_confirmed) >= min_venues:
                base_asset = str(symbol).split("/", 1)[0].strip().upper()
                allowed, gate_reason = self._entry_gate_allows(base_asset)
                if not allowed:
                    for component, route_symbol, _confirmed in spot_confirmed:
                        self._record_evaluation(
                            str(component.get("exchange_name")), route_symbol,
                            "SPOT_LONG", "entry_gate_blocked:" + gate_reason,
                        )
                    self._count("entry_gate_blocked:" + gate_reason[:60])
                    self._count("spot_entry_blocked:" + gate_reason[:60])
                    if self._entries_halted():
                        break
                    continue
                eligible = []
                for component, route_symbol, confirmed_signal in spot_confirmed:
                    try:
                        candidate = self._spot_candidate(
                            symbol, spot_symbol, component, confirmed_signal
                        )
                    except Exception as exc:
                        logger.warning(
                            "Directional Spot sizing failed for %s on %s: %s",
                            route_symbol, component.get("exchange_name"), exc,
                        )
                        continue
                    if candidate is not None:
                        eligible.append(candidate)
                if not eligible:
                    self._count("spot_confirmed_but_not_executable")
                if eligible:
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
            futures_confirmed = []
            base = symbol.split("/", 1)[0]
            futures_symbol = routes.get(
                DirectionalAction.FUTURES_SHORT, f"{base}/USDT:USDT"
            )
            for component in components:
                route_symbol = component.get("symbol_routes", {}).get(symbol, futures_symbol)
                try:
                    evaluation = component["market_data_provider"].evaluate(route_symbol)
                    signal = evaluation.signal
                    eval_reason = str(getattr(evaluation, "reason", "unknown"))
                    self._record_evaluation(
                        str(component.get("exchange_name")), route_symbol, "FUTURES_SHORT", eval_reason
                    )
                    if signal is None:
                        self._count("futures_no_signal:" + eval_reason[:60])
                    elif signal.action == DirectionalAction.FUTURES_SHORT:
                        futures_confirmed.append((component, route_symbol, signal))
                except Exception as exc:
                    logger.warning("Directional Futures candidate evaluation failed for %s on %s: %s",
                                   route_symbol, component.get("exchange_name"), exc)
                if self._entries_halted():
                    break
            if self._entries_halted():
                break
            if len(futures_confirmed) >= min_venues:
                futures_confirmed = self._newest_synchronized(futures_confirmed, min_venues)
                if self._entries_halted():
                    break
            if len(futures_confirmed) < min_venues:
                self._count("futures_insufficient_venues")
                continue
            base_asset = str(symbol).split("/", 1)[0].strip().upper()
            allowed, gate_reason = self._entry_gate_allows(base_asset)
            if not allowed:
                for component, route_symbol, _confirmed in futures_confirmed:
                    self._record_evaluation(
                        str(component.get("exchange_name")), route_symbol,
                        "FUTURES_SHORT", "entry_gate_blocked:" + gate_reason,
                    )
                self._count("entry_gate_blocked:" + gate_reason[:60])
                self._count("futures_entry_blocked:" + gate_reason[:60])
                if self._entries_halted():
                    break
                continue
            futures_eligible = []
            for component, route_symbol, confirmed_signal in futures_confirmed:
                try:
                    candidate = self._futures_candidate(
                        symbol, futures_symbol, component, confirmed_signal
                    )
                except Exception as exc:
                    logger.warning(
                        "Directional Futures sizing failed for %s on %s: %s",
                        route_symbol, component.get("exchange_name"), exc,
                    )
                    continue
                if candidate is not None:
                    futures_eligible.append(candidate)
            if not futures_eligible:
                self._count("futures_confirmed_but_not_executable")
                continue
            selected = min(futures_eligible, key=lambda item: item["score"])
            execution_result = self._execute_futures_candidate(selected)
            if execution_result is not None:
                results.append(execution_result)
            if self._entries_halted():
                break

        return results
