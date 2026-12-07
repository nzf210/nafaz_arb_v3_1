"""Hedge-shared universe trust-boundary tests for the Directional runner.

Extracted from test_directional_runner.py to keep that file within the
SonarQube 500-line limit. Python trusts Hedge's venue selection and validates
only envelope integrity (staleness, size, asset grouping).
"""

import json

from types import SimpleNamespace

import pytest

from directional_regime import DirectionalAction
from directional_runner import (
    DirectionalMarketConstraints, DirectionalRiskSnapshot,
    DirectionalRunner, DirectionalRunnerConfig,
)
from directional_targets import TargetPlan

class FakeRedis:
    def __init__(self, store=None, halted=False):
        self.store = dict(store or {})
        self.halted = halted

    def get(self, key):
        value = self.store.get(key)
        if isinstance(value, bytes):
            return value
        return self.store.get(key)

    def set(self, key, value):
        if key == "core:kill_switch":
            self.halted = str(value).lower() == "true"
        self.store[key] = value

    def hincrby(self, key, field, delta):
        self.store.setdefault(key, {})

class FakeMarketProvider:
    def __init__(self, signal):
        self.signal = signal
        self.calls = []

    def evaluate(self, symbol):
        self.calls.append(symbol)
        return SimpleNamespace(signal=self.signal)

class FakeRiskProvider:
    def snapshot(self, exchange, symbol, market_type):
        return DirectionalRiskSnapshot(100, 2, 2, 50, 50)

class FakeConstraintsProvider:
    def constraints(self, exchange, symbol, market_type, entry_price):
        return DirectionalMarketConstraints(0.1, 1, 0.001, 0.001, 5)

class FakeOptimizer:
    def __init__(self, accepted=True):
        self.accepted = accepted
        self.calls = []

    def plan(self, symbol, side, quantity, entry_reference):
        self.calls.append((symbol, side, quantity))
        return SimpleNamespace(plan=SimpleNamespace(
            accepted=self.accepted, side=side, order_type="MARKET",
            limit_price=None, reason="test",
        ))

class FakeExecutor:
    def __init__(self):
        self.calls = []

    def execute(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(status="PROTECTED", symbol=kwargs["symbol"])

def _signal(action=DirectionalAction.SPOT_LONG):
    return SimpleNamespace(
        action=action,
        entry_price=100,
        initial_stop=95,
        targets=TargetPlan(108, 110, 1.5, 2),
        signal_timestamp_ms=123456789,
    )

def _runner(signal, halted=False, accepted=True):
    provider = FakeMarketProvider(signal)
    spot_optimizer = FakeOptimizer(accepted)
    perp_optimizer = FakeOptimizer(accepted)
    spot_executor = FakeExecutor()
    perp_executor = FakeExecutor()
    spot_provider = FakeMarketProvider(signal)
    perp_provider = FakeMarketProvider(signal)
    components = {
        DirectionalAction.SPOT_LONG: {
            "market_data_provider": spot_provider, "exchange_name": "okx", "market_type": "spot",
            "execution_optimizer": spot_optimizer, "order_executor": spot_executor,
        },
        DirectionalAction.FUTURES_SHORT: {
            "market_data_provider": perp_provider, "exchange_name": "mexc", "market_type": "linear_perpetual",
            "execution_optimizer": perp_optimizer, "order_executor": perp_executor,
        },
    }
    runner = DirectionalRunner(
        ["BTC/USDT"], DirectionalRunnerConfig(0.02, 2),
        components, FakeRiskProvider(), FakeConstraintsProvider(), FakeRedis(halted),
        symbol_routes={"BTC/USDT": {
            DirectionalAction.SPOT_LONG: "BTC/USDT",
            DirectionalAction.FUTURES_SHORT: "BTC/USDT:USDT",
        }},
        universe_mode="configured",
    )
    runner.spot_candidates = (
        components[DirectionalAction.SPOT_LONG],
        {
            "market_data_provider": FakeMarketProvider(signal),
            "exchange_name": "zbybit", "market_type": "spot",
            "execution_optimizer": FakeOptimizer(accepted),
            "order_executor": FakeExecutor(),
        },
    )
    runner.futures_candidates = (
        components[DirectionalAction.FUTURES_SHORT],
        {
            "market_data_provider": FakeMarketProvider(signal),
            "exchange_name": "zbybit", "market_type": "linear_perpetual",
            "execution_optimizer": FakeOptimizer(accepted),
            "order_executor": FakeExecutor(),
        },
    )
    return runner, spot_optimizer, perp_optimizer, spot_executor, perp_executor, provider

def test_hedge_shared_universe_trusts_hedge_venue_selection():
    import json

    class PoolRedis(FakeRedis):
        def get(self, key):
            if key == "directional:opportunities:active":
                return json.dumps({
                    "schema_version": "directional.universe.v1",
                    "version": 12345,
                    "generated_at_ms": 12345,
                    "status": "ready",
                    "market_count": 4,
                    "assets": {
                        "SOL": [
                            {
                                "schema_version": "directional.v1",
                                "exchange": "okx",
                                "symbol": "SOL/USDT",
                                "market_type": "spot",
                            },
                            {
                                "schema_version": "directional.v1",
                                "exchange": "mexc",
                                "symbol": "SOL/USDT",
                                "market_type": "spot",
                            },
                        ],
                        "XRP": [
                            {
                                "schema_version": "directional.v1",
                                "exchange": "mexc",
                                "symbol": "XRP/USDT:USDT",
                                "market_type": "linear_perp",
                            },
                            {
                                "schema_version": "directional.v1",
                                "exchange": "okx",
                                "symbol": "XRP/USDT:USDT",
                                "market_type": "linear_perp",
                            },
                        ],
                    },
                })
            return super().get(key)

    runner, *_ = _runner(_signal())
    runner.universe_mode = "hedge_shared"
    runner.redis = PoolRedis()
    runner.clock_ms = lambda: 12345
    assert runner._active_universe() == [
        ("SOL/USDT", {DirectionalAction.SPOT_LONG: "SOL/USDT"}),
        ("XRP/USDT", {DirectionalAction.FUTURES_SHORT: "XRP/USDT:USDT"}),
    ]



def test_hedge_shared_universe_rejects_stale_snapshot():
    import json

    runner, *_ = _runner(_signal())
    runner.universe_mode = "hedge_shared"
    runner.clock_ms = lambda: 200_000

    class PoolRedis(FakeRedis):
        def get(self, key):
            if key == "directional:opportunities:active":
                return json.dumps({
                    "schema_version": "directional.universe.v1",
                    "version": 12345,
                    "generated_at_ms": 12345,
                    "status": "ready",
                    "market_count": 1,
                    "assets": {"BTC": [{
                        "schema_version": "directional.v1",
                        "exchange": "okx",
                        "symbol": "BTC/USDT",
                        "market_type": "spot",
                    }]},
                })
            return super().get(key)

    runner.redis = PoolRedis()
    assert runner._active_universe() == []


def test_hedge_shared_universe_rejects_oversized_payload_before_json_decode():
    runner, *_ = _runner(_signal())
    runner.universe_mode = "hedge_shared"

    class OversizedRedis(FakeRedis):
        def get(self, key):
            if key == "directional:opportunities:active":
                return b"x" * (8 * 1024 * 1024 + 1)
            return super().get(key)

    runner.redis = OversizedRedis()
    assert runner._active_universe() == []


def test_hedge_shared_universe_rejects_market_under_wrong_asset_group():
    import json

    runner, *_ = _runner(_signal())
    runner.universe_mode = "hedge_shared"
    runner.clock_ms = lambda: 12345

    class MismatchedRedis(FakeRedis):
        def get(self, key):
            if key == "directional:opportunities:active":
                return json.dumps({
                    "schema_version": "directional.universe.v1",
                    "version": 12345,
                    "generated_at_ms": 12345,
                    "status": "ready",
                    "market_count": 1,
                    "assets": {"ETH": [{
                        "schema_version": "directional.v1",
                        "exchange": "okx",
                        "symbol": "BTC/USDT",
                        "market_type": "spot",
                    }]},
                })
            return super().get(key)

    runner.redis = MismatchedRedis()
    assert runner._active_universe() == []


