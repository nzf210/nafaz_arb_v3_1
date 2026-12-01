from types import SimpleNamespace

from ccxt_directional_order_adapter import NormalizedEntryOrder
from directional_execution import ExecutionPlan
from directional_lifecycle import PositionState
from directional_order_executor import DirectionalOrderExecutor
from directional_protection import NormalizedProtectiveOrder
from directional_regime import DirectionalAction, MarketRegime
from directional_targets import TargetPlan


class FakeRedis:
    def __init__(self):
        self.values = {}

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value):
        self.values[key] = value


class FakeStore:
    def __init__(self):
        self.positions = {}
        self.orders = []
        self.events = []
        self.claimed_signals = set()
        self.signal_outcomes = []

    def claim_signal(self, signal):
        signal_id = signal["signal_id"]
        if signal_id in self.claimed_signals:
            return False
        self.claimed_signals.add(signal_id)
        return True

    def record_signal_outcome(self, signal, result):
        self.signal_outcomes.append((signal["signal_id"], result))
        return True

    def create_directional_position(self, position):
        self.positions[position["position_id"]] = dict(position)
        self.positions[position["position_id"]]["protection_status"] = "PENDING"
        return True

    def load_open_directional_positions(self):
        return [p for p in self.positions.values() if p["status"] not in ("CLOSED", "CANCELLED")]

    def update_directional_position(self, position_id, updates):
        self.positions[position_id].update(updates)
        return True

    def record_directional_event(self, position_id, event_type, payload):
        self.events.append((position_id, event_type, payload))
        return True

    def upsert_directional_order(self, order):
        self.orders.append(order)
        return True


class FakeRiskManager:
    def __init__(self, allow=True):
        self.allow = allow
        self.released = []

    def reserve_position(self, **kwargs):
        return self.allow

    def release_position(self, position_id):
        self.released.append(position_id)
        return True


class FakeOrderAdapter:
    market_type = "spot"

    def __init__(self, order=None, close_flat=True, cancel_final="canceled"):
        self.order = order or NormalizedEntryOrder(
            "entry-1", "BTC/USDT", "buy", "market", 0.01, 0.01,
            50000, "closed", "cid-1", {"status": "closed"},
        )
        self.close_flat = close_flat
        self.cancel_final = cancel_final

    def fetch_spot_base_balance(self, symbol):
        return 0.0

    def place_entry(self, symbol, side, quantity, plan, client_order_id):
        return self.order

    def cancel_entry(self, order_id, symbol):
        return self.order

    def fetch_order(self, order_id, symbol, requested_quantity):
        return NormalizedEntryOrder(
            self.order.order_id, self.order.symbol, self.order.side,
            self.order.order_type, self.order.requested_quantity,
            self.order.filled_quantity, self.order.average_price,
            self.cancel_final, self.order.client_order_id, self.order.raw_response,
        )

    def close_position(self, symbol, position_side, quantity, pre_entry_base_balance=None):
        return {"id": "emergency-1", "type": "market", "side": "sell",
                "amount": quantity, "filled": quantity, "status": "closed"}, self.close_flat


class FakeProtectionAdapter:
    def __init__(self, valid=True):
        self.valid = valid

    def place_stop_market(self, symbol, side, quantity, trigger_price, reduce_only, client_order_id):
        return NormalizedProtectiveOrder(
            "stop-1", symbol, "stop_market", side, quantity,
            trigger_price, self.valid, "open",
        )

    def fetch_stop_order(self, order_id, symbol):
        return NormalizedProtectiveOrder(
            order_id, symbol, "stop_market", "sell", 0.01,
            49000, self.valid, "open",
        )


def _signal():
    return SimpleNamespace(
        action=DirectionalAction.SPOT_LONG,
        initial_stop=49000,
        targets=TargetPlan(51000, 52000, 1.5, 2.0),
        atr_1h_snapshot=100,
        regime=MarketRegime.BULLISH_STRONG,
    )


def _executor(order=None, protection=None, allow_risk=True, close_flat=True, cancel_final="canceled"):
    store = FakeStore()
    manager = __import__("directional_position_manager").DirectionalPositionManager(store)
    risk = FakeRiskManager(allow_risk)
    adapter = FakeOrderAdapter(order, close_flat, cancel_final)
    redis = FakeRedis()
    executor = DirectionalOrderExecutor(
        store, manager, risk, adapter, FakeProtectionAdapter(protection is not False), redis,
        clock_ms=lambda: 123,
    )
    return executor, store, risk, adapter, redis


def _plan():
    return ExecutionPlan(True, "MARKET", "BUY", 0.01, None, "urgency_market")


def test_directional_order_executor_opens_and_protects_single_leg_position():
    executor, store, risk, adapter, redis = _executor()
    result = executor.execute(
        _signal(), "okx", "BTC/USDT", 0.01, 1.0, 0.2, 50, _plan()
    )
    assert result.status == "PROTECTED"
    position = store.positions[result.position_id]
    assert position["status"] == "PROTECTED"
    assert position["quantity"] == 0.01
    assert position["protection_status"] == "VERIFIED"
    assert redis.get("core:kill_switch") is None


def test_directional_order_executor_releases_budget_when_risk_is_rejected():
    executor, store, risk, adapter, redis = _executor(allow_risk=False)
    result = executor.execute(
        _signal(), "okx", "BTC/USDT", 0.01, 1.0, 0.2, 50, _plan()
    )
    assert result.status == "CANCELLED"
    assert store.positions[result.position_id]["status"] == "CANCELLED"
    assert not risk.released


def test_directional_order_executor_uses_partial_fill_and_verifies_protection():
    order = NormalizedEntryOrder(
        "entry-partial", "BTC/USDT", "buy", "limit", 0.01, 0.005,
        50000, "open", "cid-partial", {"status": "open"},
    )
    executor, store, risk, adapter, redis = _executor(order=order, cancel_final="canceled")
    result = executor.execute(
        _signal(), "okx", "BTC/USDT", 0.01, 1.0, 0.2, 50,
        ExecutionPlan(True, "LIMIT", "BUY", 0.01, 49900, "passive_limit"),
    )
    assert result.status == "PROTECTED"
    assert result.filled_quantity == 0.005
    assert store.positions[result.position_id]["quantity"] == 0.005


def test_directional_order_executor_halts_if_entry_order_remains_open_after_cancel():
    order = NormalizedEntryOrder(
        "entry-open", "BTC/USDT", "buy", "limit", 0.01, 0.002,
        50000, "open", "cid-open", {"status": "open"},
    )
    executor, store, risk, adapter, redis = _executor(order=order, cancel_final="open")
    result = executor.execute(
        _signal(), "okx", "BTC/USDT", 0.01, 1.0, 0.2, 50,
        ExecutionPlan(True, "LIMIT", "BUY", 0.01, 49900, "passive_limit"),
    )
    assert result.status == "EMERGENCY_EXIT"
    assert redis.get("core:kill_switch") == "true"
    assert store.positions[result.position_id]["status"] == "EMERGENCY_EXIT"


def test_directional_order_executor_emergency_closes_if_protection_fails():
    executor, store, risk, adapter, redis = _executor(protection=False)
    result = executor.execute(
        _signal(), "okx", "BTC/USDT", 0.01, 1.0, 0.2, 50, _plan()
    )
    assert result.status == "CLOSED"
    assert result.close_verified is True
    assert store.positions[result.position_id]["status"] == "CLOSED"
    assert risk.released == [result.position_id]



def test_directional_order_executor_releases_reservations_for_confirmed_zero_fill():
    order = NormalizedEntryOrder(
        "entry-empty", "BTC/USDT", "buy", "market", 0.01, 0,
        None, "canceled", "cid-empty", {"status": "canceled"},
    )
    executor, store, risk, adapter, redis = _executor(order=order)
    result = executor.execute(
        _signal(), "okx", "BTC/USDT", 0.01, 1.0, 0.2, 50, _plan()
    )
    assert result.status == "CANCELLED"
    assert risk.released == [result.position_id]
    assert store.positions[result.position_id]["status"] == "CANCELLED"


def test_directional_order_executor_emergency_closes_overfill():
    order = NormalizedEntryOrder(
        "entry-overfill", "BTC/USDT", "buy", "market", 0.02, 0.02,
        50000, "closed", "cid-overfill", {"status": "closed"},
    )
    executor, store, risk, adapter, redis = _executor(order=order)
    result = executor.execute(
        _signal(), "okx", "BTC/USDT", 0.01, 1.0, 0.2, 50, _plan()
    )
    assert result.status == "CLOSED"
    assert result.close_verified
    assert store.positions[result.position_id]["quantity"] == 0.02
    assert risk.released == [result.position_id]


def test_directional_order_executor_keeps_risk_reserved_when_emergency_close_is_unverified():
    executor, store, risk, adapter, redis = _executor(protection=False, close_flat=False)
    result = executor.execute(
        _signal(), "okx", "BTC/USDT", 0.01, 1.0, 0.2, 50, _plan()
    )
    assert result.status == "EMERGENCY_EXIT"
    assert not result.close_verified
    assert store.positions[result.position_id]["status"] == "EMERGENCY_EXIT"
    assert not risk.released
    assert redis.get("core:kill_switch") == "true"


def test_directional_order_executor_persists_unknown_entry_submission_and_halts():
    class TimeoutAdapter(FakeOrderAdapter):
        def place_entry(self, symbol, side, quantity, plan, client_order_id):
            raise RuntimeError("request timed out after submission")

    store = FakeStore()
    manager = __import__("directional_position_manager").DirectionalPositionManager(store)
    risk = FakeRiskManager()
    redis = FakeRedis()
    executor = DirectionalOrderExecutor(
        store, manager, risk, TimeoutAdapter(), FakeProtectionAdapter(), redis
    )
    result = executor.execute(
        _signal(), "okx", "BTC/USDT", 0.01, 1.0, 0.2, 50, _plan()
    )
    assert result.status == "EMERGENCY_EXIT"
    assert store.positions[result.position_id]["status"] == "EMERGENCY_EXIT"
    assert any(order["status"] == "SUBMISSION_UNKNOWN" for order in store.orders)
    assert redis.get("core:kill_switch") == "true"
    assert not risk.released



def test_directional_order_executor_durably_deduplicates_repeated_signal_id():
    executor, store, risk, adapter, redis = _executor()
    first = executor.execute(
        _signal(), "okx", "BTC/USDT", 0.01, 1.0, 0.2, 50, _plan(),
        signal_id="directional_v1:okx:spot:BTC/USDT:SPOT_LONG:12345",
    )
    second = executor.execute(
        _signal(), "okx", "BTC/USDT", 0.01, 1.0, 0.2, 50, _plan(),
        signal_id="directional_v1:okx:spot:BTC/USDT:SPOT_LONG:12345",
    )
    assert first.status == "PROTECTED"
    assert second.status == "DUPLICATE_SIGNAL"
    assert len(store.positions) == 1
    assert len({
        order["exchange_order_id"] for order in store.orders
        if order["order_role"] == "ENTRY"
    }) == 1
    assert store.signal_outcomes[0][1]["status"] == "PROTECTED"


def test_directional_order_executor_halts_if_durable_signal_claim_is_unavailable():
    executor, store, risk, adapter, redis = _executor()
    store.claim_signal = lambda signal: None
    result = executor.execute(
        _signal(), "okx", "BTC/USDT", 0.01, 1.0, 0.2, 50, _plan(),
        signal_id="directional_v1:okx:spot:BTC/USDT:SPOT_LONG:999",
    )
    assert result.status == "HALTED"
    assert redis.get("core:kill_switch") == "true"
    assert store.positions == {}
