"""Cross-venue confirmation contract tests for the Directional runner.

Extracted from test_directional_runner.py to keep that file within the
SonarQube 500-line limit. These tests pin the minimum-two-venue contract:
one venue can never satisfy confirmation, and only venues agreeing on the
same signal candle count toward confirmation, for both Spot LONG and
Futures SHORT.
"""

from types import SimpleNamespace

import pytest

from directional_regime import DirectionalAction
from directional_runner import (
    DirectionalMarketConstraints, DirectionalRiskSnapshot,
    DirectionalRunner, DirectionalRunnerConfig,
)
from directional_targets import TargetPlan

class FakeRedis:
    def __init__(self, halted=False):
        self.halted = halted
        self.counters = {}

    def get(self, key):
        return "true" if self.halted else "false"

    def set(self, key, value):
        if key == "core:kill_switch":
            self.halted = str(value).lower() == "true"

    def hincrby(self, key, field, delta=1):
        bucket = self.counters.setdefault(key, {})
        bucket[field] = bucket.get(field, 0) + delta
        return bucket[field]

    def hset(self, key, mapping=None, **kwargs):
        self.counters.setdefault(key, {}).update(mapping or kwargs)

    def expire(self, key, seconds):
        return True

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

def _signal_with_ts(timestamp_ms, action=DirectionalAction.SPOT_LONG):
    signal = _signal(action)
    signal.signal_timestamp_ms = timestamp_ms
    return signal
def test_min_venues_defaults_to_two_for_cross_venue_confirmation():
    assert DirectionalRunnerConfig(0.02, 2).min_venues == 2


def test_min_venues_rejects_invalid_values():
    for bad in (0, -1, 1.5, True, "1"):
        with pytest.raises(ValueError):
            DirectionalRunnerConfig(0.02, 2, min_venues=bad)


def test_single_venue_can_never_satisfy_cross_venue_confirmation():
    runner, _, _, spot_exec, _, _ = _runner(_signal())
    # Only one spot venue produces a candidate; the second never sees a signal.
    runner.spot_candidates = (
        runner.spot_candidates[0],
        {
            "market_data_provider": FakeMarketProvider(None),
            "exchange_name": "zbybit", "market_type": "spot",
            "execution_optimizer": FakeOptimizer(True),
            "order_executor": FakeExecutor(),
        },
    )
    assert runner.scan_once() == []
    assert not spot_exec.calls


def test_min_venues_one_allows_single_venue_signal_to_trade():
    runner, _, _, spot_exec, _, _ = _runner(_signal_with_ts(1_700_000_000_000))
    runner.config = DirectionalRunnerConfig(0.02, 2, min_venues=1)
    # Only OKX produces a signal; single-venue opt-out must execute it.
    runner.spot_candidates = (runner.spot_candidates[0],)
    results = runner.scan_once()
    assert len(results) == 1
    assert spot_exec.calls and spot_exec.calls[0]["exchange"] == "okx"


class UnsupportedProtection:
    def supports_protective_stop(self, symbol):
        return False


def test_spot_venue_without_trigger_stop_support_is_not_routed():
    runner, _, _, spot_exec, _, _ = _runner(_signal_with_ts(1_700_000_000_000))
    runner.config = DirectionalRunnerConfig(0.02, 2, min_venues=1)
    venue = dict(
        runner.spot_candidates[0], protection_adapter=UnsupportedProtection()
    )
    runner.spot_candidates = (venue,)
    assert runner.scan_once() == []
    assert not spot_exec.calls
    # The unsupported venue is dropped before evaluation, so it cannot even
    # produce a signal that would later need an emergency close.
    assert venue["market_data_provider"].calls == []
    metrics = runner.redis.counters["directional:executor:metrics"]
    assert metrics["spot_protection_unsupported:okx"] == 1


def test_spot_venue_with_trigger_stop_support_still_routes():
    runner, _, _, spot_exec, _, _ = _runner(_signal_with_ts(1_700_000_000_000))
    runner.config = DirectionalRunnerConfig(0.02, 2, min_venues=1)

    class SupportedProtection:
        def supports_protective_stop(self, symbol):
            return True

    venue = dict(
        runner.spot_candidates[0], protection_adapter=SupportedProtection()
    )
    runner.spot_candidates = (venue,)
    results = runner.scan_once()
    assert len(results) == 1
    assert spot_exec.calls and spot_exec.calls[0]["exchange"] == "okx"


def test_min_venues_one_allows_single_futures_venue_signal_to_trade():
    runner, _, _, _, perp_exec, _ = _runner(
        _signal_with_ts(1_700_000_000_000, DirectionalAction.FUTURES_SHORT)
    )
    runner.config = DirectionalRunnerConfig(0.02, 2, min_venues=1)
    runner.futures_candidates = (runner.futures_candidates[0],)
    results = runner.scan_once()
    assert len(results) == 1
    assert perp_exec.calls and perp_exec.calls[0]["exchange"] == "mexc"


def test_two_venue_config_still_blocks_single_venue_signal():
    runner, _, _, spot_exec, _, _ = _runner(_signal())
    runner.config = DirectionalRunnerConfig(0.02, 2, min_venues=2)
    runner.spot_candidates = (
        runner.spot_candidates[0],
        {
            "market_data_provider": FakeMarketProvider(None),
            "exchange_name": "zbybit", "market_type": "spot",
            "execution_optimizer": FakeOptimizer(True),
            "order_executor": FakeExecutor(),
        },
    )
    assert runner.scan_once() == []
    assert not spot_exec.calls

def _signal_with_ts(timestamp_ms, action=DirectionalAction.SPOT_LONG):
    signal = _signal(action)
    signal.signal_timestamp_ms = timestamp_ms
    return signal

def test_two_venues_with_same_candle_timestamp_satisfy_confirmation():
    runner, _, _, spot_exec, _, _ = _runner(_signal_with_ts(1_700_000_000_000))
    results = runner.scan_once()
    assert len(results) == 1
    assert spot_exec.calls and spot_exec.calls[0]["exchange"] == "okx"

def test_two_venues_with_different_candle_timestamps_are_not_synchronized():
    runner, _, _, spot_exec, _, _ = _runner(_signal_with_ts(1_700_000_000_000))
    # Second venue confirms the same direction but on a different candle.
    runner.spot_candidates = (
        runner.spot_candidates[0],
        {
            "market_data_provider": FakeMarketProvider(_signal_with_ts(1_700_000_900_000)),
            "exchange_name": "zbybit", "market_type": "spot",
            "execution_optimizer": FakeOptimizer(True),
            "order_executor": FakeExecutor(),
        },
    )
    assert runner.scan_once() == []
    assert not spot_exec.calls

def test_futures_short_requires_two_synchronized_venues_too():
    runner, _, _, _, perp_exec, _ = _runner(_signal_with_ts(1_700_000_000_000, DirectionalAction.FUTURES_SHORT))
    runner.futures_candidates = (
        runner.futures_candidates[0],
        {
            "market_data_provider": FakeMarketProvider(_signal_with_ts(1_700_000_900_000, DirectionalAction.FUTURES_SHORT)),
            "exchange_name": "zbybit", "market_type": "linear_perpetual",
            "execution_optimizer": FakeOptimizer(True),
            "order_executor": FakeExecutor(),
        },
    )
    assert runner.scan_once() == []
    assert not perp_exec.calls

def test_spot_long_rejected_by_all_venues_does_not_become_futures_short():
    runner, _, _, spot_exec, perp_exec, _ = _runner(_signal_with_ts(1_700_000_000_000))
    # Spot venues see a bullish signal but fail execution planning.
    runner.spot_candidates = tuple(
        {
            "market_data_provider": FakeMarketProvider(_signal_with_ts(1_700_000_000_000)),
            "exchange_name": name, "market_type": "spot",
            "execution_optimizer": FakeOptimizer(False),
            "order_executor": FakeExecutor(),
        }
        for name in ("okx", "zbybit")
    )
    assert runner.scan_once() == []
    assert not spot_exec.calls
    assert not perp_exec.calls


from types import SimpleNamespace

import pytest

from directional_regime import DirectionalAction
from directional_runner import (
    DirectionalMarketConstraints, DirectionalRiskSnapshot,
    DirectionalRunner, DirectionalRunnerConfig,
)
from directional_targets import TargetPlan


class FakeRedis:
    def __init__(self, halted=False):
        self.halted = halted
        self.counters = {}

    def get(self, key):
        return "true" if self.halted else "false"

    def set(self, key, value):
        if key == "core:kill_switch":
            self.halted = str(value).lower() == "true"

    def hincrby(self, key, field, delta=1):
        bucket = self.counters.setdefault(key, {})
        bucket[field] = bucket.get(field, 0) + delta
        return bucket[field]

    def hset(self, key, mapping=None, **kwargs):
        self.counters.setdefault(key, {}).update(mapping or kwargs)

    def expire(self, key, seconds):
        return True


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


def test_confirmation_survives_a_venue_that_cannot_size_or_fund():
    """Two venues confirming the signal is the entry contract.

    A venue that confirms the strategy but cannot size/fund the order must not
    veto the entry on a healthy venue; previously sizing was part of the venue
    count, so one empty balance blocked every Directional entry.
    """
    runner, _, _, spot_exec, _, _ = _runner(_signal_with_ts(1_700_000_000_000))
    runner.spot_candidates = (
        runner.spot_candidates[0],
        {
            "market_data_provider": FakeMarketProvider(_signal_with_ts(1_700_000_000_000)),
            "exchange_name": "zbybit", "market_type": "spot",
            "execution_optimizer": FakeOptimizer(True),
            "order_executor": FakeExecutor(),
        },
    )

    def snapshot(exchange, symbol, market_type):
        if exchange == "zbybit":
            return DirectionalRiskSnapshot(100, 2, 2, 0, 0)
        return DirectionalRiskSnapshot(100, 2, 2, 50, 50)

    runner.risk_snapshot_provider = SimpleNamespace(snapshot=snapshot)
    results = runner.scan_once()
    assert len(results) == 1
    assert spot_exec.calls and spot_exec.calls[0]["exchange"] == "okx"


def test_newest_candle_group_needs_min_venues_but_behind_venue_does_not_veto():
    """One venue lagging a candle must not block two venues confirming the same one."""
    runner, _, _, spot_exec, _, _ = _runner(_signal_with_ts(1_700_000_000_000))
    runner.spot_candidates = (
        runner.spot_candidates[0],
        runner.spot_candidates[1],
        {
            "market_data_provider": FakeMarketProvider(_signal_with_ts(1_700_000_900_000)),
            "exchange_name": "zthird", "market_type": "spot",
            "execution_optimizer": FakeOptimizer(True),
            "order_executor": FakeExecutor(),
        },
    )
    results = runner.scan_once()
    assert len(results) == 1
    assert spot_exec.calls
