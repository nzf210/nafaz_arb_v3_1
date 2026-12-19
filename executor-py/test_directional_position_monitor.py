from types import SimpleNamespace

from directional_position_monitor import DirectionalPositionMonitor


class FakeRedis:
    def __init__(self):
        self.values = {}

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value):
        self.values[key] = value


class FakeStore:
    def __init__(self, positions):
        self.positions = positions
        self.events = []

    def load_open_directional_positions(self):
        return list(self.positions)

    def record_directional_event(self, position_id, event_type, payload):
        self.events.append((position_id, event_type, payload))
        return True

    def update_directional_position(self, position_id, updates):
        for position in self.positions:
            if position["position_id"] == position_id:
                position.update(updates)
                return True
        return False


class FakeProvider:
    def monitor(self, symbol):
        return SimpleNamespace(
            current_price=109, regime="BULLISH_STRONG",
            atr_1h=2, swing_low_1h=100, swing_high_1h=110,
        )


class FakeExitManager:
    def __init__(self):
        self.calls = []

    def process_update(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(status="TRAILING")


def test_monitor_processes_protected_positions_even_when_global_kill_switch_is_on():
    store = FakeStore([{
        "position_id": "p1", "status": "PROTECTED",
        "exchange": "okx", "market_type": "spot", "symbol": "BTC/USDT",
    }])
    redis = FakeRedis()
    redis.set("core:kill_switch", "true")
    exit_manager = FakeExitManager()
    monitor = DirectionalPositionMonitor(
        store, {("okx", "spot"): FakeProvider()},
        {("okx", "spot"): exit_manager}, redis,
    )
    result = monitor.scan_once()
    assert len(result) == 1
    assert len(exit_manager.calls) == 1
    assert exit_manager.calls[0]["current_price"] == 109


def test_monitor_halts_entries_when_position_market_data_dependencies_are_missing():
    store = FakeStore([{
        "position_id": "p2", "status": "TRAILING",
        "exchange": "mexc", "market_type": "linear_perpetual",
        "symbol": "BTC/USDT:USDT",
    }])
    redis = FakeRedis()
    monitor = DirectionalPositionMonitor(store, {}, {}, redis)
    assert monitor.scan_once() == []
    assert redis.get("core:kill_switch") == "true"
    assert store.events[0][1] == "POSITION_MONITOR_UNAVAILABLE"


def test_monitor_retries_transient_market_data_errors_before_halting():
    store = FakeStore([{
        "position_id": "p7", "status": "PROTECTED",
        "exchange": "okx", "market_type": "spot", "symbol": "BTC/USDT",
    }])
    redis = FakeRedis()

    class FlakyProvider(FakeProvider):
        def __init__(self):
            self.calls = 0

        def monitor(self, symbol):
            self.calls += 1
            if self.calls < 3:
                raise TimeoutError("okx GET /market/candles timed out")
            return super().monitor(symbol)

    provider = FlakyProvider()
    exit_manager = FakeExitManager()
    monitor = DirectionalPositionMonitor(
        store, {("okx", "spot"): provider},
        {("okx", "spot"): exit_manager}, redis,
        sleeper=lambda _seconds: None,
    )
    monitor.scan_once()
    assert provider.calls == 3
    assert len(exit_manager.calls) == 1
    assert redis.get("core:kill_switch") is None


def test_monitor_clears_its_own_stale_halt_after_a_clean_cycle():
    store = FakeStore([{
        "position_id": "p8", "status": "PROTECTED",
        "exchange": "okx", "market_type": "spot", "symbol": "BTC/USDT",
    }])
    redis = FakeRedis()
    redis.set("core:kill_switch", "true")
    redis.set(
        "core:kill_switch_reason",
        "auto:directional_monitor:position_monitor_error:okx GET /market/candles",
    )
    monitor = DirectionalPositionMonitor(
        store, {("okx", "spot"): FakeProvider()},
        {("okx", "spot"): FakeExitManager()}, redis,
    )
    monitor.scan_once()
    assert redis.get("core:kill_switch") == "false"
    assert redis.get("core:kill_switch_reason") == ""


def test_monitor_keeps_halt_when_every_retry_fails():
    store = FakeStore([{
        "position_id": "p9", "status": "PROTECTED",
        "exchange": "okx", "market_type": "spot", "symbol": "BTC/USDT",
    }])
    redis = FakeRedis()

    class DeadProvider(FakeProvider):
        def monitor(self, symbol):
            raise TimeoutError("okx unreachable")

    monitor = DirectionalPositionMonitor(
        store, {("okx", "spot"): DeadProvider()},
        {("okx", "spot"): FakeExitManager()}, redis,
        sleeper=lambda _seconds: None,
    )
    monitor.scan_once()
    assert redis.get("core:kill_switch") == "true"
    assert "position_monitor_error" in redis.get("core:kill_switch_reason")
    assert store.events[0][1] == "POSITION_MONITOR_ERROR"


def test_monitor_ignores_positions_not_yet_protected():
    store = FakeStore([{
        "position_id": "p3", "status": "ENTRY_PENDING",
        "exchange": "okx", "market_type": "spot", "symbol": "BTC/USDT",
    }])
    monitor = DirectionalPositionMonitor(store, {}, {}, FakeRedis())
    assert monitor.scan_once() == []



def test_monitor_retries_emergency_exit_even_when_market_data_is_unavailable():
    store = FakeStore([{
        "position_id": "p4", "status": "EMERGENCY_EXIT",
        "exchange": "okx", "market_type": "spot", "symbol": "BTC/USDT",
    }])
    class EmergencyManager(FakeExitManager):
        def retry_emergency_exit(self, position_id):
            self.calls.append({"position_id": position_id, "retry": True})
            return SimpleNamespace(status="CLOSED")
    manager = EmergencyManager()
    monitor = DirectionalPositionMonitor(
        store, {}, {("okx", "spot"): manager}, FakeRedis(),
    )
    result = monitor.scan_once()
    assert result[0].status == "CLOSED"
    assert manager.calls == [{"position_id": "p4", "retry": True}]


def test_monitor_persists_unrealized_pnl_for_open_positions():
    store = FakeStore([{
        "position_id": "p5", "status": "PROTECTED",
        "exchange": "okx", "market_type": "spot", "symbol": "BTC/USDT",
        "side": "LONG", "entry_price": 100, "quantity": 0.5,
    }])
    exit_manager = FakeExitManager()
    monitor = DirectionalPositionMonitor(
        store, {("okx", "spot"): FakeProvider()},
        {("okx", "spot"): exit_manager}, FakeRedis(),
    )
    monitor.scan_once()
    assert store.positions[0]["unrealized_pnl_usdt"] == 4.5  # (109 - 100) * 0.5



class ManualCloseManager(FakeExitManager):
    def manual_close(self, position_id):
        self.calls.append({"position_id": position_id, "manual": True})
        return SimpleNamespace(
            status="CLOSED", reason="MANUAL_CLOSE_TELEGRAM",
            quantity=1.0, order_id="close-1",
        )


def test_monitor_manual_close_routes_to_the_position_exit_manager():
    store = FakeStore([{
        "position_id": "p6", "status": "PROTECTED",
        "exchange": "okx", "market_type": "spot", "symbol": "BTC/USDT",
        "quantity": 1.0, "side": "LONG",
    }])
    manager = ManualCloseManager()
    monitor = DirectionalPositionMonitor(
        store, {}, {("okx", "spot"): manager}, FakeRedis(),
        active_routes={("okx", "spot")},
    )
    result = monitor.manual_close("p6")
    assert result.status == "CLOSED"
    assert manager.calls == [{"position_id": "p6", "manual": True}]


def test_monitor_manual_close_reports_missing_position():
    monitor = DirectionalPositionMonitor(
        FakeStore([]), {}, {}, FakeRedis(),
    )
    result = monitor.manual_close("missing")
    assert result.status == "NOT_FOUND"
    assert result.reason == "position_not_open"


def test_monitor_manual_close_refuses_an_inactive_route():
    store = FakeStore([{
        "position_id": "p7", "status": "PROTECTED",
        "exchange": "mexc", "market_type": "spot", "symbol": "BTC/USDT",
        "quantity": 1.0, "side": "LONG",
    }])
    monitor = DirectionalPositionMonitor(
        store, {}, {("mexc", "spot"): ManualCloseManager()}, FakeRedis(),
        active_routes={("okx", "spot")},
    )
    result = monitor.manual_close("p7")
    assert result.status == "ROUTE_UNAVAILABLE"
    assert result.reason == "exit_route_not_active"
