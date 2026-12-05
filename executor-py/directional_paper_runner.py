"""Paper-only adapter for the production DirectionalRunner.

DirectionalRunner retains the production signal, venue-selection, risk-budget,
and position-sizing logic. This module replaces its order-executor boundary with
PaperDirectionalOrchestrator and requires caller-supplied non-live market-data,
risk-snapshot, constraints, and execution-plan providers.
"""
from dataclasses import dataclass
import hashlib
from typing import Any, Mapping, Sequence

from directional_regime import DirectionalAction
from directional_runner import DirectionalRunner


@dataclass(frozen=True)
class PaperExecutionResult:
    position_id: str
    status: str
    reason: str
    filled_quantity: float = 0.0
    entry_order_id: str = None


class PaperDirectionalOrderExecutor:
    """Implements DirectionalRunner's execute contract without live adapters."""

    def __init__(self, orchestrator: Any, db_store: Any, redis_client: Any):
        self.orchestrator = orchestrator
        self.db_store = db_store
        self.redis = redis_client
        self.market_type = orchestrator.market_type
        if getattr(orchestrator, "exchange", None) != "paper":
            raise ValueError("paper executor requires a paper orchestrator")

    def _halt(self, reason: str):
        try:
            self.redis.set("core:kill_switch_reason", f"auto:paper_runner:{reason}")
            self.redis.set("core:kill_switch", "true")
        except Exception:
            pass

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
        parent_position_id=None,
        price_tolerance: float = 0.0,
        signal_id: str = None,
    ) -> PaperExecutionResult:
        if parent_position_id is not None:
            raise ValueError("paper runner does not support hedge-child entries")
        expected = (
            DirectionalAction.SPOT_LONG if self.market_type == "spot"
            else DirectionalAction.FUTURES_SHORT
        )
        if signal.action != expected:
            raise ValueError("signal action does not match paper executor market")
        if not signal_id or not str(signal_id).strip():
            self._halt("signal_identity_missing")
            return PaperExecutionResult("", "HALTED", "signal_identity_missing")
        if not execution_plan.accepted:
            return PaperExecutionResult("", "REJECTED", "execution_plan_not_accepted")

        strategy_type = "SPOT_LONG" if expected == DirectionalAction.SPOT_LONG else "FUTURES_SHORT"
        digest = hashlib.sha256(str(signal_id).encode("utf-8")).hexdigest()
        position_id = f"paper-dir-{digest[:32]}"
        client_order_id = f"paper-entry-{digest[:24]}"
        signal_payload = {
            "signal_id": str(signal_id),
            "profile_id": "directional_v1",
            "route_type": self.market_type,
            "base_asset": str(symbol).split("/", 1)[0].split(":", 1)[0].upper(),
            "target_notional_usdt": float(notional_usdt),
            "strategy_type": strategy_type,
            "exchange": "paper",
            "symbol": str(symbol),
        }
        claim = self.db_store.claim_signal(signal_payload)
        if claim is None:
            self._halt("durable_signal_idempotency_unavailable")
            return PaperExecutionResult(position_id, "HALTED", "durable_signal_idempotency_unavailable")
        if not claim:
            return PaperExecutionResult(position_id, "DUPLICATE_SIGNAL", "signal_already_claimed")

        position = {
            "position_id": position_id,
            "risk_group_id": position_id,
            "strategy_type": strategy_type,
            "exchange": "paper",
            "market_type": self.market_type,
            "symbol": symbol,
            "side": "LONG" if self.market_type == "spot" else "SHORT",
            "risk_budget_usdt": float(group_budget_usdt),
            "reserved_risk_usdt": float(risk_amount_usdt),
            "initial_sl": float(signal.initial_stop),
            "current_sl": float(signal.initial_stop),
            "tp1_price": float(signal.targets.tp1),
            "tp2_price": float(signal.targets.tp2),
            "atr_1h_snapshot": float(signal.atr_1h_snapshot),
            "regime_4h_snapshot": {"regime": signal.regime.value},
            "quantity": 0.0,
            "notional_usdt": 0.0,
        }
        try:
            result = self.orchestrator.open_from_signal(
                position,
                quantity=float(quantity),
                execution_plan=execution_plan,
                group_budget_usdt=float(group_budget_usdt),
                risk_amount_usdt=float(risk_amount_usdt),
                notional_usdt=float(notional_usdt),
                client_order_id=client_order_id,
            )
            status = str(result.get("status") or "UNKNOWN")
            reason = "paper_entry_lifecycle_completed" if status == "PROTECTED" else status.lower()
            filled = float(result.get("filled_quantity") or 0.0)
            order_id = result.get("entry_order_id")
        except Exception as exc:
            status, reason, filled, order_id = "ERROR", f"paper_entry_error:{exc}", 0.0, None
            self._halt(reason)

        try:
            persisted = self.db_store.record_signal_outcome(
                signal_payload,
                {
                    "status": status,
                    "reason": reason,
                    "effective_notional_usdt": float(notional_usdt),
                },
            )
            if persisted is False:
                self._halt("signal_outcome_persistence_failed")
                status, reason = "HALTED", "signal_outcome_persistence_failed"
        except Exception as exc:
            self._halt(f"signal_outcome_persistence_failed:{exc}")
            status, reason = "HALTED", "signal_outcome_persistence_failed"

        if status not in ("PROTECTED", "CANCELLED", "DUPLICATE_SIGNAL"):
            self._halt(f"paper_entry_not_protected:{status}")
        return PaperExecutionResult(position_id, status, reason, filled, order_id)


class PaperDirectionalRunner:
    """Compose production DirectionalRunner with paper-only order executors.

    Market-data providers, risk snapshots, venue constraints and execution
    optimizers are injected. They must be offline/replay-backed or otherwise
    explicitly paper-safe; no CCXT/live exchange clients are constructed here.
    """

    def __init__(
        self,
        symbols: Sequence[str],
        config: Any,
        components: Mapping[DirectionalAction, Mapping[str, Any]],
        risk_snapshot_provider: Any,
        constraints_provider: Any,
        redis_client: Any,
        orchestrators: Mapping[str, Any],
        db_store: Any,
        *,
        symbol_routes=None,
        spot_candidates=None,
        futures_candidates=None,
        universe_mode="hedge_shared",
    ):
        required = {
            DirectionalAction.SPOT_LONG: "spot",
            DirectionalAction.FUTURES_SHORT: "linear_perpetual",
        }
        if set(required) - set(components):
            raise ValueError("paper runner requires both Spot and Futures components")
        self.orchestrators = dict(orchestrators)
        if set(required.values()) - set(self.orchestrators):
            raise ValueError("paper runner requires Spot and Futures paper orchestrators")
        for market_type in required.values():
            orchestrator = self.orchestrators[market_type]
            if getattr(orchestrator, "market_type", None) != market_type or getattr(orchestrator, "exchange", None) != "paper":
                raise ValueError("paper orchestrator market identity mismatch")

        self.db_store = db_store
        self.redis = redis_client

        def wrap(action, component):
            item = dict(component)
            market_type = required[action]
            if item.get("market_type") != market_type:
                raise ValueError(f"{action.value} component market_type mismatch")
            provider = item.get("market_data_provider")
            optimizer = item.get("execution_optimizer")
            if provider is None or not callable(getattr(provider, "evaluate", None)):
                raise ValueError("paper market-data provider must expose evaluate(symbol)")
            if optimizer is None or not callable(getattr(optimizer, "plan", None)):
                raise ValueError("paper execution optimizer must expose plan(...)")
            # Deliberately discard any supplied order_executor. The only
            # executor retained by the runner is the paper facade below.
            item["order_executor"] = PaperDirectionalOrderExecutor(
                self.orchestrators[market_type], db_store, redis_client
            )
            return item

        wrapped_components = {
            action: wrap(action, component)
            for action, component in components.items()
        }
        wrapped_spot = tuple(
            wrap(DirectionalAction.SPOT_LONG, item) for item in (spot_candidates or ())
        )
        wrapped_futures = tuple(
            wrap(DirectionalAction.FUTURES_SHORT, item) for item in (futures_candidates or ())
        )
        self.runner = DirectionalRunner(
            symbols, config, wrapped_components, risk_snapshot_provider,
            constraints_provider, redis_client, symbol_routes=symbol_routes,
            spot_candidates=wrapped_spot, futures_candidates=wrapped_futures,
            universe_mode=universe_mode,
        )

    def scan_once(self):
        return self.runner.scan_once()

    def run_forever(self, *args, **kwargs):
        return self.runner.run_forever(*args, **kwargs)
