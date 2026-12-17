from types import SimpleNamespace
import threading

import pytest

import directional_runtime as runtime_module
from directional_runtime import DirectionalRuntime, build_directional_runtime


class FakeRecovery:
    def __init__(self, ready=True):
        self.ready = ready
        self.calls = 0

    def recover(self):
        self.calls += 1
        return SimpleNamespace(ready_for_new_entries=self.ready, issues=[])


class FakeRunner:
    def __init__(self):
        self.calls = []

    def run_forever(self, interval, stop_event):
        self.calls.append(interval)
        stop_event.wait(0.05)


class FakeMonitor(FakeRunner):
    interval_seconds = 0.02

    def _halt(self, reason):
        self.halt_reason = reason


class FakeReconciler:
    def __init__(self, error=False):
        self.error = error
        self.calls = 0

    def reconcile(self):
        self.calls += 1
        if self.error:
            raise RuntimeError("reconcile test failure")
        return []


def test_directional_runtime_start_and_stop_owns_all_worker_threads():
    runner, monitor = FakeRunner(), FakeMonitor()
    reconciler, recovery = FakeReconciler(), FakeRecovery()
    runtime = DirectionalRuntime(runner, monitor, reconciler, recovery, 0.02, 0.02)

    runtime.start()
    assert recovery.calls == 1
    assert len(runtime.threads) == 3
    assert all(thread.is_alive() for thread in runtime.threads)
    runtime.stop(join_timeout=1)
    assert all(not thread.is_alive() for thread in runtime.threads)
    assert runner.calls == [0.02]
    assert monitor.calls == [0.02]
    assert reconciler.calls >= 1


def test_directional_runtime_starts_workers_but_recovery_controls_entry_gate():
    runner, monitor = FakeRunner(), FakeMonitor()
    reconciler, recovery = FakeReconciler(), FakeRecovery(ready=False)
    runtime = DirectionalRuntime(runner, monitor, reconciler, recovery, 0.02, 0.02)
    runtime.start()
    assert len(runtime.threads) == 3
    runtime.stop(join_timeout=1)


def test_directional_runtime_reconcile_failure_halts_entries():
    monitor = FakeMonitor()
    runtime = DirectionalRuntime(
        FakeRunner(), monitor, FakeReconciler(error=True), FakeRecovery(), 0.02, 0.005
    )
    worker = threading.Thread(target=runtime._reconcile_loop)
    worker.start()
    worker.join(timeout=0.1)
    runtime.stop(join_timeout=0.1)
    assert monitor.halt_reason == "reconciliation_loop_failed"


def test_directional_runtime_reconcile_failure_during_shutdown_does_not_halt():
    monitor = FakeMonitor()
    runtime = DirectionalRuntime(
        FakeRunner(), monitor, FakeReconciler(error=True), FakeRecovery(), 0.02, 0.005
    )
    runtime.stop_event.set()
    runtime._reconcile_loop()
    assert not hasattr(monitor, "halt_reason")


def test_build_directional_runtime_rejects_disabled_config():
    with pytest.raises(ValueError, match="disabled"):
        build_directional_runtime({"enabled": False}, object(), object(), {})


def _runtime_config():
    return {
        "enabled": True,
        "universe_mode": "hedge_shared",
        "symbols": [],
        "symbol_routes": {},
        "timeframes": {"regime": "4h", "structure": "1h", "entry": "15m", "execution": "5m"},
        "exchanges": {"spot_long": "auto", "futures_short": "auto"},
        "indicators": {
            "ema_fast_period": 5, "ema_slow_period": 10, "adx_period": 3,
            "atr_period": 3, "slope_lookback": 2, "volume_lookback": 3,
            "swing_left_bars": 2, "swing_right_bars": 2,
            "candle_limit_4h": 30, "candle_limit_1h": 30,
            "candle_limit_15m": 30, "candle_limit_5m": 10, "orderbook_limit": 10,
            "max_candle_staleness_intervals": 2,
            "max_ticker_staleness_ms": 30000,
        },
        "regime": {
            "adx_sideways_max": 10, "adx_weak_min": 15,
            "adx_strong_min": 25, "atr_pct_extreme_min": 10,
        },
        "entry": {"minimum_volume_ratio_15m": 1.2},
        "entry_limits": {
            "min_seconds_between_entries": 300,
            "symbol_cooldown_seconds": 1800,
            "symbol_emergency_cooldown_seconds": 14400,
            "max_entries_per_day": 8,
            "max_consecutive_emergency_exits": 3,
            "max_open_positions": 3,
        },
        "stop": {"buffer_atr": 0.5},
        "take_profit": {"minimum_net_reward_risk": 1.2, "tp1_fraction": None},
        "risk": {
            "risk_pct": 0.02, "max_trade_risk_usdt": 1,
            "max_daily_loss_usdt": 3, "max_portfolio_risk_usdt": 3,
            "total_allocation_usdt": 50,
            "futures_margin_buffer_pct": 20,
            "equity_routes": [
                {"exchange": "okx", "market_type": "spot"},
                {"exchange": "mexc", "market_type": "linear_perpetual"},
            ],
            "balance_params": {
                "okx:spot": {"type": "spot"},
                "okx:linear_perpetual": {"type": "swap"},
                "mexc:spot": {"type": "spot"},
                "mexc:linear_perpetual": {"type": "swap"},
            },
        },
        "execution_5m": {
            "body_threshold_pct": 0.5, "volume_ratio_threshold": 1.2,
            "max_chase_pct": 0.5, "max_spread_pct": 0.2,
            "max_slippage_pct": 0.1, "min_depth_multiple": 2,
            "market_urgency_threshold": 0.8, "funding_buffer_pct": 0.05,
            "passive_offset_ticks": 0,
        },
        "runtime": {
            "scan_interval_seconds": 60, "monitor_interval_seconds": 300,
            "reconcile_interval_seconds": 60,
        },
    }


def test_build_directional_runtime_assembles_both_routes(monkeypatch):
    class FakeConstraints:
        def __init__(self, *args):
            pass

        def constraints(self, exchange, symbol, market_type, price):
            return SimpleNamespace(
                cost_per_unit_usdt=0.1, contract_multiplier=1.0,
                quantity_step=0.001, minimum_quantity=0.001,
                minimum_notional_usdt=5.0, base_quantity_step=0.001,
                base_minimum_quantity=0.001, price_tick_size=0.01,
            )

        def cost_per_base_unit(self, exchange, symbol, market_type, price):
            return 0.1

    class FakeExitManager:
        def __init__(self, *args, **kwargs):
            pass

    class FakeClient:
        def market(self, symbol):
            return {
                "symbol": symbol, "spot": True, "swap": True, "linear": True,
                "active": True, "quote": "USDT", "settle": "USDT",
            }

    class FakeAdapter:
        def __init__(self, client, market_type):
            self.market_type = market_type

    market_data_configs = []

    class FakeMarketData:
        def __init__(self, *args, **kwargs):
            market_data_configs.append(args[5])

    class FakeOptimizer:
        def __init__(self, *args, **kwargs):
            pass

    class FakeMonitor:
        def __init__(self, *args, **kwargs):
            self.interval_seconds = kwargs.get("interval_seconds", 1)

    class FakeRunner:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class FakeAccountProvider:
        def __init__(self, *args, **kwargs):
            pass

    class FakeRiskSnapshot:
        def __init__(self, *args, **kwargs):
            pass

    class FakeManager:
        def __init__(self, *args, **kwargs):
            pass

    class FakeExchangeState:
        def __init__(self, *args, **kwargs):
            pass

    class FakeReconciler:
        def __init__(self, *args, **kwargs):
            pass

    class FakeRecovery:
        def __init__(self, *args, **kwargs):
            pass

    monkeypatch.setattr(runtime_module, "CCXTDirectionalAccountProvider", FakeAccountProvider)
    monkeypatch.setattr(runtime_module, "CCXTMarketConstraintsProvider", FakeConstraints)
    monkeypatch.setattr(runtime_module, "DirectionalRiskSnapshotProvider", FakeRiskSnapshot)
    monkeypatch.setattr(runtime_module, "DirectionalRiskManager", FakeManager)
    monkeypatch.setattr(runtime_module, "DirectionalPositionManager", FakeManager)
    monkeypatch.setattr(runtime_module, "RedisDirectionalMarketDataProvider", FakeMarketData)
    monkeypatch.setattr(runtime_module, "CCXTDirectionalOrderAdapter", FakeAdapter)
    monkeypatch.setattr(runtime_module, "CCXTTriggerProtectionAdapter", FakeAdapter)
    monkeypatch.setattr(runtime_module, "CCXTExecutionOptimizer", FakeOptimizer)
    monkeypatch.setattr(runtime_module, "DirectionalExitManager", FakeExitManager)
    monkeypatch.setattr(runtime_module, "DirectionalRunner", FakeRunner)
    monkeypatch.setattr(runtime_module, "DirectionalPositionMonitor", FakeMonitor)
    monkeypatch.setattr(runtime_module, "CCXTDirectionalExchangeStateProvider", FakeExchangeState)
    monkeypatch.setattr(runtime_module, "DirectionalReconciler", FakeReconciler)
    monkeypatch.setattr(runtime_module, "DirectionalRecovery", FakeRecovery)

    class FakeDB:
        def validate_directional_allocation_cap(self, expected):
            return expected == 50

    runtime = build_directional_runtime(
        _runtime_config(), FakeDB(), object(), {"okx": FakeClient(), "mexc": FakeClient()}
    )
    assert isinstance(runtime, DirectionalRuntime)
    assert set(runtime.runner.kwargs["components"]) == {
        runtime_module.DirectionalAction.SPOT_LONG,
        runtime_module.DirectionalAction.FUTURES_SHORT,
    }
    assert runtime.scan_interval_seconds == 30
    assert runtime.reconcile_interval_seconds == 60
    assert len(market_data_configs) == 4
    assert all(cfg.max_candle_staleness_intervals == 2 for cfg in market_data_configs)
    assert all(cfg.max_ticker_staleness_ms == 30000 for cfg in market_data_configs)
    assert runtime.runner.kwargs["entry_gate"] is not None


def test_build_directional_runtime_auto_futures_uses_two_linear_contract_venues(monkeypatch):
    class FakeConstraints:
        def __init__(self, *args):
            pass

        def constraints(self, exchange, symbol, market_type, price):
            return SimpleNamespace(
                cost_per_unit_usdt=0.1, contract_multiplier=1.0,
                quantity_step=0.001, minimum_quantity=0.001,
                minimum_notional_usdt=5.0, base_quantity_step=0.001,
                base_minimum_quantity=0.001, price_tick_size=0.01,
            )

        def cost_per_base_unit(self, exchange, symbol, market_type, price):
            return 0.1

    class FakeClient:
        def market(self, symbol):
            return {
                "symbol": symbol, "spot": True, "swap": True, "linear": True,
                "active": True, "quote": "USDT", "settle": "USDT",
            }

    class FakeAdapter:
        def __init__(self, client, market_type):
            self.market_type = market_type

    class FakeMarketData:
        def __init__(self, *args, **kwargs):
            pass

    class FakeOptimizer:
        def __init__(self, *args, **kwargs):
            pass

    class FakeMonitor:
        def __init__(self, *args, **kwargs):
            self.interval_seconds = kwargs.get("interval_seconds", 1)

    class FakeRunner:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class FakeNoop:
        def __init__(self, *args, **kwargs):
            pass

    monkeypatch.setattr(runtime_module, "CCXTDirectionalAccountProvider", FakeNoop)
    monkeypatch.setattr(runtime_module, "CCXTMarketConstraintsProvider", FakeConstraints)
    monkeypatch.setattr(runtime_module, "DirectionalRiskSnapshotProvider", FakeNoop)
    monkeypatch.setattr(runtime_module, "DirectionalRiskManager", FakeNoop)
    monkeypatch.setattr(runtime_module, "DirectionalPositionManager", FakeNoop)
    monkeypatch.setattr(runtime_module, "RedisDirectionalMarketDataProvider", FakeMarketData)
    monkeypatch.setattr(runtime_module, "CCXTDirectionalOrderAdapter", FakeAdapter)
    monkeypatch.setattr(runtime_module, "CCXTTriggerProtectionAdapter", FakeAdapter)
    monkeypatch.setattr(runtime_module, "CCXTExecutionOptimizer", FakeOptimizer)
    monkeypatch.setattr(runtime_module, "DirectionalExitManager", FakeNoop)
    monkeypatch.setattr(runtime_module, "DirectionalRunner", FakeRunner)
    monkeypatch.setattr(runtime_module, "DirectionalPositionMonitor", FakeMonitor)
    monkeypatch.setattr(runtime_module, "CCXTDirectionalExchangeStateProvider", FakeNoop)
    monkeypatch.setattr(runtime_module, "DirectionalReconciler", FakeNoop)
    monkeypatch.setattr(runtime_module, "DirectionalRecovery", FakeNoop)

    class FakeDB:
        def validate_directional_allocation_cap(self, expected):
            return expected == 50

    config = _runtime_config()
    config["exchanges"]["futures_short"] = "auto"
    config["risk"]["balance_params"]["okx:linear_perpetual"] = {"type": "swap"}
    config["risk"]["balance_params"]["mexc:spot"] = {"type": "spot"}
    runtime = build_directional_runtime(
        config, FakeDB(), object(),
        {"okx": FakeClient(), "mexc": FakeClient()},
    )
    futures = runtime.runner.kwargs["futures_candidates"]
    assert {item["exchange_name"] for item in futures} == {"okx", "mexc"}
    assert all(item["market_type"] == "linear_perpetual" for item in futures)
