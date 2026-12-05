from types import SimpleNamespace

import pytest

from directional_execution import ExecutionPlan
from directional_paper_orchestrator import PaperDirectionalOrchestrator
from directional_paper_runner import PaperDirectionalOrderExecutor, PaperDirectionalRunner
from directional_paper_runtime import PaperDirectionalRuntime
from directional_regime import DirectionalAction, MarketRegime
from directional_runner import (
    DirectionalMarketConstraints, DirectionalRiskSnapshot, DirectionalRunnerConfig,
)
from directional_targets import TargetPlan


class Store:
    def __init__(self):
        self.position = None
        self.orders = []
        self.events = []
        self.claimed = set()
        self.outcomes = []

    def create_directional_position(self, position):
        if self.position is not None:
            return False
        self.position = dict(position)
        return True

    def load_open_directional_positions(self):
        if self.position is None or self.position["status"] in ("CLOSED", "CANCELLED"):
            return []
        return [self.position]

    def update_directional_position(self, position_id, updates):
        self.position.update(updates)
        return True

    def record_directional_event(self, position_id, event_type, payload):
        self.events.append((event_type, payload))
        return True

    def upsert_directional_order(self, order):
        self.orders.append(order)
        return True

    def update_directional_order_status(self, order_id, status):
        return True

    def claim_signal(self, payload):
        signal_id = payload["signal_id"]
        if signal_id in self.claimed:
            return False
        self.claimed.add(signal_id)
        return True

    def record_signal_outcome(self, payload, outcome):
        self.outcomes.append((payload, outcome))
        return True

    def record_directional_pnl_event(self, **event):
        return True


class Risk:
    def reserve_position(self, **kwargs):
        return True

    def release_position(self, position_id):
        return True


class Redis:
    def __init__(self):
        self.values = {"core:kill_switch": "false"}

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value):
        self.values[key] = value


class MarketProvider:
    def __init__(self, signal):
        self.signal = signal

    def evaluate(self, symbol):
        return SimpleNamespace(signal=self.signal)


class Optimizer:
    def plan(self, symbol, side, quantity, entry_reference):
        return SimpleNamespace(
            plan=ExecutionPlan(True, "MARKET", side, quantity, None, "paper_test"),
            spread_pct=0.0,
            estimated_slippage_pct=0.0,
            available_depth_quote_usdt=10000.0,
            estimated_execution_price=entry_reference,
        )


class RiskSnapshots:
    def snapshot(self, exchange, symbol, market_type):
        return DirectionalRiskSnapshot(100.0, 2.0, 2.0, 50.0, 50.0)


class Constraints:
    def constraints(self, exchange, symbol, market_type, entry_price):
        return DirectionalMarketConstraints(0.1, 1.0, 0.001, 0.001, 5.0)


class ForbiddenLiveExecutor:
    def execute(self, **kwargs):
        raise AssertionError("live executor must never be called by paper runner")


def _signal(action=DirectionalAction.SPOT_LONG):
    return SimpleNamespace(
        action=action,
        entry_price=100.0,
        initial_stop=95.0,
        targets=TargetPlan(108.0, 115.0, 1.6, 3.0),
        atr_1h_snapshot=2.0,
        regime=MarketRegime.BULLISH_STRONG if action == DirectionalAction.SPOT_LONG else MarketRegime.BEARISH_STRONG,
        signal_timestamp_ms=1234567890000,
    )


def _orchestrator(runtime, store, risk, redis, market_type):
    return PaperDirectionalOrchestrator(
        runtime, store, risk, redis, market_type,
        stop_buffer_atr=0.5, quantity_step=0.001, minimum_quantity=0.001,
    )


def test_paper_order_executor_claims_signal_and_opens_through_paper_orchestrator(tmp_path):
    runtime = PaperDirectionalRuntime(str(tmp_path / "paper-executor.sqlite3"), {"BTC/USDT": 100.0})
    store, risk, redis = Store(), Risk(), Redis()
    orchestrator = _orchestrator(runtime, store, risk, redis, "spot")
    executor = PaperDirectionalOrderExecutor(orchestrator, store, redis)
    result = executor.execute(
        signal=_signal(),
        exchange="venue-a",
        symbol="BTC/USDT",
        quantity=0.2,
        group_budget_usdt=2.0,
        risk_amount_usdt=1.02,
        notional_usdt=20.0,
        execution_plan=ExecutionPlan(True, "MARKET", "BUY", 0.2, None, "paper"),
        signal_id="directional_v1:spot_long:BTC:1234567890000",
    )
    assert result.status == "PROTECTED"
    assert store.position["exchange"] == "paper"
    assert store.position["status"] == "PROTECTED"
    assert runtime.spot_balance("BTC/USDT") == pytest.approx(0.2)
    assert store.outcomes[-1][1]["status"] == "PROTECTED"

    duplicate = executor.execute(
        signal=_signal(), exchange="venue-a", symbol="BTC/USDT",
        quantity=0.2, group_budget_usdt=2.0, risk_amount_usdt=1.02,
        notional_usdt=20.0,
        execution_plan=ExecutionPlan(True, "MARKET", "BUY", 0.2, None, "paper"),
        signal_id="directional_v1:spot_long:BTC:1234567890000",
    )
    assert duplicate.status == "DUPLICATE_SIGNAL"
    assert runtime.spot_balance("BTC/USDT") == pytest.approx(0.2)


def test_paper_directional_runner_reuses_production_sizing_but_replaces_live_executor(tmp_path):
    runtime = PaperDirectionalRuntime(str(tmp_path / "paper-runner.sqlite3"), {"BTC/USDT": 100.0})
    store, risk, redis = Store(), Risk(), Redis()
    orchestrators = {
        "spot": _orchestrator(runtime, store, risk, redis, "spot"),
        "linear_perpetual": _orchestrator(runtime, store, risk, redis, "linear_perpetual"),
    }
    signal = _signal()
    spot_base = {
        "market_data_provider": MarketProvider(signal),
        "exchange_name": "paper-venue-a",
        "market_type": "spot",
        "execution_optimizer": Optimizer(),
        "order_executor": ForbiddenLiveExecutor(),
    }
    spot_other = {
        **spot_base,
        "market_data_provider": MarketProvider(signal),
        "exchange_name": "paper-venue-b",
        "order_executor": ForbiddenLiveExecutor(),
    }
    futures_signal = _signal(DirectionalAction.FUTURES_SHORT)
    futures_base = {
        "market_data_provider": MarketProvider(futures_signal),
        "exchange_name": "paper-futures-a",
        "market_type": "linear_perpetual",
        "execution_optimizer": Optimizer(),
        "order_executor": ForbiddenLiveExecutor(),
    }
    futures_other = {
        **futures_base,
        "market_data_provider": MarketProvider(futures_signal),
        "exchange_name": "paper-futures-b",
        "order_executor": ForbiddenLiveExecutor(),
    }
    runner = PaperDirectionalRunner(
        ["BTC/USDT"],
        DirectionalRunnerConfig(0.02, 2.0),
        {
            DirectionalAction.SPOT_LONG: spot_base,
            DirectionalAction.FUTURES_SHORT: futures_base,
        },
        RiskSnapshots(), Constraints(), redis, orchestrators, store,
        symbol_routes={"BTC/USDT": {
            DirectionalAction.SPOT_LONG: "BTC/USDT",
            DirectionalAction.FUTURES_SHORT: "BTC/USDT",
        }},
        spot_candidates=(spot_base, spot_other),
        futures_candidates=(futures_base, futures_other),
        universe_mode="configured",
    )

    results = runner.scan_once()
    assert len(results) == 1
    assert results[0].status == "PROTECTED"
    assert store.position["status"] == "PROTECTED"
    assert store.position["exchange"] == "paper"
    assert store.position["quantity"] > 0
    assert runtime.spot_balance("BTC/USDT") == pytest.approx(store.position["quantity"])
    assert len(store.claimed) == 1


def test_paper_directional_runner_routes_futures_short_to_paper_perpetual_adapter(tmp_path):
    symbol = "BTC/USDT:USDT"
    runtime = PaperDirectionalRuntime(
        str(tmp_path / "paper-futures-runner.sqlite3"), {symbol: 100.0}
    )
    store, risk, redis = Store(), Risk(), Redis()
    orchestrators = {
        "spot": _orchestrator(runtime, store, risk, redis, "spot"),
        "linear_perpetual": _orchestrator(runtime, store, risk, redis, "linear_perpetual"),
    }
    no_spot = MarketProvider(None)
    short_signal = _signal(DirectionalAction.FUTURES_SHORT)
    spot_component = {
        "market_data_provider": no_spot,
        "exchange_name": "paper-spot-a",
        "market_type": "spot",
        "execution_optimizer": Optimizer(),
        "order_executor": ForbiddenLiveExecutor(),
    }
    spot_other = {
        **spot_component,
        "market_data_provider": MarketProvider(None),
        "exchange_name": "paper-spot-b",
    }
    futures_component = {
        "market_data_provider": MarketProvider(short_signal),
        "exchange_name": "paper-futures-a",
        "market_type": "linear_perpetual",
        "execution_optimizer": Optimizer(),
        "order_executor": ForbiddenLiveExecutor(),
    }
    futures_other = {
        **futures_component,
        "market_data_provider": MarketProvider(short_signal),
        "exchange_name": "paper-futures-b",
    }
    runner = PaperDirectionalRunner(
        ["BTC/USDT"],
        DirectionalRunnerConfig(0.02, 2.0),
        {
            DirectionalAction.SPOT_LONG: spot_component,
            DirectionalAction.FUTURES_SHORT: futures_component,
        },
        RiskSnapshots(), Constraints(), redis, orchestrators, store,
        symbol_routes={"BTC/USDT": {
            DirectionalAction.SPOT_LONG: "BTC/USDT",
            DirectionalAction.FUTURES_SHORT: symbol,
        }},
        spot_candidates=(spot_component, spot_other),
        futures_candidates=(futures_component, futures_other),
        universe_mode="configured",
    )

    results = runner.scan_once()
    assert len(results) == 1
    assert results[0].status == "PROTECTED"
    assert store.position["strategy_type"] == "FUTURES_SHORT"
    assert store.position["market_type"] == "linear_perpetual"
    assert store.position["side"] == "SHORT"
    assert runtime.short_quantity(symbol) == pytest.approx(store.position["quantity"])
    assert store.position["exchange_stop_order_id"]
