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

    def get(self, key):
        return "true" if self.halted else "false"

    def set(self, key, value):
        if key == "core:kill_switch":
            self.halted = str(value).lower() == "true"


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


def test_runner_routes_spot_long_to_spot_exchange_and_sizer():
    runner, spot_opt, perp_opt, spot_exec, perp_exec, provider = _runner(_signal())
    results = runner.scan_once()
    assert len(results) == 1
    assert spot_opt.calls[0][1] == "BUY"
    assert spot_exec.calls[0]["exchange"] == "okx"
    assert not perp_exec.calls
    assert spot_exec.calls[0]["risk_amount_usdt"] <= 2


def test_runner_routes_futures_short_to_perpetual_exchange():
    runner, spot_opt, perp_opt, spot_exec, perp_exec, provider = _runner(
        _signal(DirectionalAction.FUTURES_SHORT)
    )
    results = runner.scan_once()
    assert len(results) == 1
    assert perp_opt.calls[0][1] == "SELL"
    assert perp_exec.calls[0]["exchange"] == "mexc"
    assert perp_exec.calls[0]["symbol"] == "BTC/USDT:USDT"
    assert "parent_position_id" not in perp_exec.calls[0]
    assert not spot_exec.calls


def test_futures_short_notional_is_limited_by_free_collateral_and_margin_buffer():
    runner, _, _, _, perp_exec, _ = _runner(_signal(DirectionalAction.FUTURES_SHORT))
    runner.config = DirectionalRunnerConfig(0.02, 2, futures_margin_buffer_pct=20)
    runner.risk_snapshot_provider = SimpleNamespace(snapshot=lambda *a: DirectionalRiskSnapshot(100, 2, 2, 50, 12))
    assert len(runner.scan_once()) == 1
    assert perp_exec.calls[0]["notional_usdt"] <= 10.0 + 1e-9


def test_futures_short_fails_closed_when_free_collateral_is_unavailable():
    runner, _, _, _, perp_exec, _ = _runner(_signal(DirectionalAction.FUTURES_SHORT))
    runner.risk_snapshot_provider = SimpleNamespace(snapshot=lambda *a: DirectionalRiskSnapshot(100, 2, 2, 50))
    assert runner.scan_once() == []
    assert runner._local_halt_reason is None
    assert not perp_exec.calls


def test_runner_stops_when_global_kill_switch_is_active_or_plan_rejected():
    halted, *_ = _runner(_signal(), halted=True)
    assert halted.scan_once() == []
    rejected, spot_opt, _, spot_exec, _, _ = _runner(_signal(), accepted=False)
    assert rejected.scan_once() == []
    assert not spot_exec.calls


def test_runner_requires_both_directional_routes():
    with pytest.raises(ValueError):
        DirectionalRunner(
            ["BTC/USDT"], DirectionalRunnerConfig(0.02, 2),
            {DirectionalAction.SPOT_LONG: {}},
            FakeRiskProvider(), FakeConstraintsProvider(), FakeRedis(),
            universe_mode="configured",
        )



def test_runner_halts_when_signal_has_no_durable_candle_timestamp():
    signal = _signal()
    del signal.signal_timestamp_ms
    runner, spot_opt, _, spot_exec, _, _ = _runner(signal)
    assert runner.scan_once() == []
    assert runner.redis.get("core:kill_switch") == "true"



def test_runner_skips_without_kill_switch_when_risk_or_allocation_is_exhausted():
    runner, spot_opt, _, spot_exec, _, _ = _runner(_signal())
    runner.risk_snapshot_provider = SimpleNamespace(
        snapshot=lambda *a: DirectionalRiskSnapshot(100, 0, 0, 0)
    )
    assert runner.scan_once() == []
    assert runner.redis.get("core:kill_switch") == "false"
    assert not spot_exec.calls


def test_runner_skips_exchange_minimum_order_without_global_kill_switch():
    runner, spot_opt, _, spot_exec, _, _ = _runner(_signal())
    runner.constraints_provider = SimpleNamespace(
        constraints=lambda *a: DirectionalMarketConstraints(0.1, 1, 0.001, 10, 5)
    )
    assert runner.scan_once() == []
    assert runner.redis.get("core:kill_switch") == "false"
    assert not spot_exec.calls



def test_runner_fails_closed_when_redis_is_unavailable():
    runner, spot_opt, _, spot_exec, _, _ = _runner(_signal())
    class BrokenRedis:
        def get(self, key):
            raise ConnectionError("redis unavailable")

        def set(self, key, value):
            raise ConnectionError("redis unavailable")
    runner.redis = BrokenRedis()
    assert runner.scan_once() == []
    assert runner._local_halt_reason == "redis_unavailable"
    assert not spot_exec.calls


def test_spot_long_selects_one_best_venue_by_total_cost():
    runner, *_ = _runner(_signal())

    class MeasuredOptimizer(FakeOptimizer):
        def __init__(self, spread, slippage, depth):
            super().__init__(True)
            self.spread_pct = spread
            self.estimated_slippage_pct = slippage
            self.available_depth_quote_usdt = depth

        def plan(self, symbol, side, quantity, entry_reference):
            self.calls.append((symbol, side, quantity))
            return SimpleNamespace(
                plan=SimpleNamespace(
                    accepted=True, side=side, order_type="MARKET",
                    limit_price=None, reason="test",
                ),
                spread_pct=self.spread_pct,
                estimated_slippage_pct=self.estimated_slippage_pct,
                available_depth_quote_usdt=self.available_depth_quote_usdt,
            )

    class CostConstraints(FakeConstraintsProvider):
        def constraints(self, exchange, symbol, market_type, entry_price):
            fee_cost = {"okx": 0.30, "bybit": 0.10, "mexc": 0.20}[exchange]
            return DirectionalMarketConstraints(fee_cost, 1, 0.001, 0.001, 5)

    def candidate(exchange, spread, slippage, depth):
        executor = FakeExecutor()
        optimizer = MeasuredOptimizer(spread, slippage, depth)
        return {
            "market_data_provider": FakeMarketProvider(_signal()),
            "exchange_name": exchange,
            "market_type": "spot",
            "execution_optimizer": optimizer,
            "order_executor": executor,
        }

    okx = candidate("okx", 0.08, 0.03, 10000)
    bybit = candidate("bybit", 0.02, 0.01, 5000)
    mexc = candidate("mexc", 0.04, 0.02, 20000)
    runner.spot_candidates = (okx, bybit, mexc)
    runner.constraints_provider = CostConstraints()

    results = runner.scan_once()

    assert len(results) == 1
    assert len(bybit["order_executor"].calls) == 1
    assert bybit["order_executor"].calls[0]["exchange"] == "bybit"
    assert not okx["order_executor"].calls
    assert not mexc["order_executor"].calls


def test_spot_long_does_not_fail_over_after_selected_venue_submission():
    runner, *_ = _runner(_signal())

    class MeasuredOptimizer(FakeOptimizer):
        def plan(self, symbol, side, quantity, entry_reference):
            return SimpleNamespace(
                plan=SimpleNamespace(
                    accepted=True, side=side, order_type="MARKET",
                    limit_price=None, reason="test",
                ),
                spread_pct=0.01, estimated_slippage_pct=0.01,
                available_depth_quote_usdt=1000,
            )

    first_executor = FakeExecutor()
    second_executor = FakeExecutor()
    runner.spot_candidates = (
        {
            "market_data_provider": FakeMarketProvider(_signal()),
            "exchange_name": "okx", "market_type": "spot",
            "execution_optimizer": MeasuredOptimizer(),
            "order_executor": first_executor,
        },
        {
            "market_data_provider": FakeMarketProvider(_signal()),
            "exchange_name": "zbybit", "market_type": "spot",
            "execution_optimizer": MeasuredOptimizer(),
            "order_executor": second_executor,
        },
    )

    results = runner.scan_once()

    assert len(results) == 1
    assert len(first_executor.calls) == 1
    assert not second_executor.calls


def test_spot_preflight_rejection_does_not_fall_back_to_another_venue():
    runner, *_ = _runner(_signal())
    selected_executor = FakeExecutor()
    other_executor = FakeExecutor()

    class AcceptedOptimizer(FakeOptimizer):
        def plan(self, symbol, side, quantity, entry_reference):
            return SimpleNamespace(
                plan=SimpleNamespace(
                    accepted=True, side=side, order_type="MARKET",
                    limit_price=None, reason="shared_snapshot_accepted",
                ),
                spread_pct=0.01, estimated_slippage_pct=0.01,
                available_depth_quote_usdt=1000,
            )

    class RejectedPreflight:
        def plan(self, symbol, side, quantity, entry_reference):
            return SimpleNamespace(
                plan=SimpleNamespace(
                    accepted=False, side=side, reason="live_price_moved",
                )
            )

    runner.spot_candidates = (
        {
            "market_data_provider": FakeMarketProvider(_signal()),
            "exchange_name": "okx", "market_type": "spot",
            "execution_optimizer": AcceptedOptimizer(),
            "execution_preflight_optimizer": RejectedPreflight(),
            "order_executor": selected_executor,
        },
        {
            "market_data_provider": FakeMarketProvider(_signal()),
            "exchange_name": "zbybit", "market_type": "spot",
            "execution_optimizer": AcceptedOptimizer(),
            "order_executor": other_executor,
        },
    )
    assert runner.scan_once() == []
    assert not selected_executor.calls
    assert not other_executor.calls


def test_futures_short_selects_best_eligible_venue_by_net_execution_cost():
    runner, *_ = _runner(_signal(DirectionalAction.FUTURES_SHORT))

    class MeasuredOptimizer(FakeOptimizer):
        def __init__(self, spread, slippage, depth, execution_price):
            super().__init__(True)
            self.spread = spread
            self.slippage = slippage
            self.depth = depth
            self.execution_price = execution_price

        def plan(self, symbol, side, quantity, entry_reference):
            self.calls.append((symbol, side, quantity))
            return SimpleNamespace(
                plan=SimpleNamespace(
                    accepted=True, side=side, order_type="MARKET",
                    limit_price=None, reason="shared_snapshot_accepted",
                ),
                spread_pct=self.spread,
                estimated_slippage_pct=self.slippage,
                available_depth_quote_usdt=self.depth,
                estimated_execution_price=self.execution_price,
            )

    class VenueCosts(FakeConstraintsProvider):
        def constraints(self, exchange, symbol, market_type, entry_price):
            fee = {"okx": 0.30, "mexc": 0.10}[exchange]
            return DirectionalMarketConstraints(fee, 1, 0.001, 0.001, 5)

    def component(exchange, spread, slippage, depth, execution_price):
        executor = FakeExecutor()
        return {
            "market_data_provider": FakeMarketProvider(_signal(DirectionalAction.FUTURES_SHORT)),
            "exchange_name": exchange,
            "market_type": "linear_perpetual",
            "execution_optimizer": MeasuredOptimizer(spread, slippage, depth, execution_price),
            "order_executor": executor,
            "symbol_routes": {"BTC/USDT": "BTC/USDT:USDT"},
        }

    okx = component("okx", 0.08, 0.03, 10000, 99.8)
    mexc = component("mexc", 0.02, 0.01, 5000, 100.1)
    runner.futures_candidates = (okx, mexc)
    runner.constraints_provider = VenueCosts()

    results = runner.scan_once()

    assert len(results) == 1
    assert len(mexc["order_executor"].calls) == 1
    assert mexc["order_executor"].calls[0]["exchange"] == "mexc"
    assert not okx["order_executor"].calls


def test_futures_live_preflight_rejection_does_not_fail_over():
    runner, *_ = _runner(_signal(DirectionalAction.FUTURES_SHORT))

    class AcceptedOptimizer(FakeOptimizer):
        def plan(self, symbol, side, quantity, entry_reference):
            return SimpleNamespace(
                plan=SimpleNamespace(
                    accepted=True, side=side, order_type="MARKET",
                    limit_price=None, reason="shared_snapshot_accepted",
                ),
                spread_pct=0.01, estimated_slippage_pct=0.01,
                available_depth_quote_usdt=1000, estimated_execution_price=100.1,
            )

    class RejectedPreflight:
        def plan(self, symbol, side, quantity, entry_reference):
            return SimpleNamespace(
                plan=SimpleNamespace(accepted=False, side=side, reason="live_book_stale")
            )

    selected_executor = FakeExecutor()
    other_executor = FakeExecutor()
    selected = {
        "market_data_provider": FakeMarketProvider(_signal(DirectionalAction.FUTURES_SHORT)),
        "exchange_name": "okx", "market_type": "linear_perpetual",
        "execution_optimizer": AcceptedOptimizer(),
        "execution_preflight_optimizer": RejectedPreflight(),
        "order_executor": selected_executor,
        "symbol_routes": {"BTC/USDT": "BTC/USDT:USDT"},
    }
    other = {
        "market_data_provider": FakeMarketProvider(_signal(DirectionalAction.FUTURES_SHORT)),
        "exchange_name": "zbybit", "market_type": "linear_perpetual",
        "execution_optimizer": AcceptedOptimizer(),
        "order_executor": other_executor,
        "symbol_routes": {"BTC/USDT": "BTC/USDT:USDT"},
    }
    runner.futures_candidates = (selected, other)

    assert runner.scan_once() == []
    assert not selected_executor.calls
    assert not other_executor.calls


def test_runner_requires_two_spot_venues_on_the_same_signal_candle():
    runner, *_ = _runner(_signal())
    runner.spot_candidates[1]["market_data_provider"].signal = SimpleNamespace(
        **{**vars(_signal()), "signal_timestamp_ms": 123456790}
    )
    assert runner.scan_once() == []


def test_runner_requires_two_futures_venues_on_the_same_signal_candle():
    runner, *_ = _runner(_signal(DirectionalAction.FUTURES_SHORT))
    runner.futures_candidates[1]["market_data_provider"].signal = SimpleNamespace(
        **{**vars(_signal(DirectionalAction.FUTURES_SHORT)), "signal_timestamp_ms": 123456790}
    )
    assert runner.scan_once() == []



def test_futures_short_signal_identity_is_shared_across_venues():
    runner, *_ = _runner(_signal(DirectionalAction.FUTURES_SHORT))
    candidates = []

    for component in runner.futures_candidates:
        route_symbol = component.get("symbol_routes", {}).get("BTC/USDT", "BTC/USDT:USDT")
        signal = component["market_data_provider"].evaluate(route_symbol).signal
        candidate = runner._futures_candidate(
            "BTC/USDT", "BTC/USDT:USDT", component, signal
        )
        assert candidate is not None
        candidates.append(candidate)

    for candidate in candidates:
        runner._execute_futures_candidate(candidate)

    signal_ids = [
        component["order_executor"].calls[0]["signal_id"]
        for component in runner.futures_candidates
    ]
    assert signal_ids == [
        "directional_v1:futures_short:BTC:123456789",
        "directional_v1:futures_short:BTC:123456789",
    ]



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


def test_min_venues_defaults_to_two_for_cross_venue_confirmation():
    assert DirectionalRunnerConfig(0.02, 2).min_venues == 2


def test_min_venues_rejects_invalid_values():
    for bad in (0, -1, 1.5, True, "1"):
        with pytest.raises(ValueError):
            DirectionalRunnerConfig(0.02, 2, min_venues=bad)


def test_single_venue_config_executes_when_only_one_venue_agrees():
    runner, spot_opt, _, spot_exec, _, _ = _runner(_signal())
    runner.config = DirectionalRunnerConfig(0.02, 2, min_venues=1)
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
    results = runner.scan_once()
    assert len(results) == 1
    assert spot_exec.calls and spot_exec.calls[0]["exchange"] == "okx"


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
