import pytest

from directional_lifecycle import PositionState
from directional_position_manager import DirectionalPositionManager
from directional_protection import NormalizedProtectiveOrder, protection_supported


class FakeStore:
    def __init__(self):
        self.positions = {}
        self.events = []
        self.orders = []

    def create_directional_position(self, position):
        self.positions[position["position_id"]] = dict(position)
        self.positions[position["position_id"]].setdefault("protection_status", "PENDING")
        return True

    def load_open_directional_positions(self):
        return [p for p in self.positions.values() if p["status"] != "CLOSED"]

    def update_directional_position(self, position_id, updates):
        self.positions[position_id].update(updates)
        return True

    def record_directional_event(self, position_id, event_type, payload):
        self.events.append((position_id, event_type, payload))
        return True

    def upsert_directional_order(self, order):
        self.orders.append(order)
        return True


class FakeProtectionAdapter:
    def __init__(self, order):
        self.order = order
        self.placed = None

    def place_stop_market(self, symbol, side, quantity, trigger_price, reduce_only, client_order_id):
        self.placed = (symbol, side, quantity, trigger_price, reduce_only, client_order_id)
        return self.order

    def fetch_stop_order(self, order_id, symbol):
        return self.order


def _position():
    return {
        "position_id": "pos-1",
        "risk_group_id": "pos-1",
        "strategy_type": "SPOT_LONG",
        "exchange": "okx",
        "market_type": "spot",
        "symbol": "BTC/USDT",
        "side": "LONG",
        "status": PositionState.PROTECTION_PENDING.value,
        "risk_budget_usdt": 0.5,
    }


def test_position_manager_marks_protected_only_after_exchange_order_verifies():
    store = FakeStore()
    manager = DirectionalPositionManager(store)
    manager.create_position(_position())
    order = NormalizedProtectiveOrder(
        "stop-1", "BTC/USDT", "stop_market", "sell", 0.01, 49000, True, "open"
    )
    result = manager.protect_position(
        "pos-1", FakeProtectionAdapter(order), 0.01, 49000, "client-stop-1"
    )
    assert result.protected is True
    assert store.positions["pos-1"]["status"] == "PROTECTED"
    assert store.positions["pos-1"]["protection_status"] == "VERIFIED"
    assert store.positions["pos-1"]["exchange_stop_order_id"] == "stop-1"
    assert store.orders[0]["reduce_only"] is True


def test_position_manager_enters_emergency_exit_when_stop_not_verified():
    store = FakeStore()
    manager = DirectionalPositionManager(store)
    manager.create_position(_position())
    order = NormalizedProtectiveOrder(
        "stop-2", "BTC/USDT", "stop_market", "sell", 0.005, 49000, False, "open"
    )
    result = manager.protect_position(
        "pos-1", FakeProtectionAdapter(order), 0.01, 49000, "client-stop-2"
    )
    assert result.protected is False
    assert result.reason == "protective_order_not_reduce_only"
    assert result.emergency_exit_required is True
    assert store.positions["pos-1"]["status"] == "EMERGENCY_EXIT"
    assert store.positions["pos-1"]["protection_status"] == "FAILED"


def test_position_manager_rejects_protection_outside_protection_pending():
    store = FakeStore()
    manager = DirectionalPositionManager(store)
    position = _position()
    position["status"] = PositionState.POSITION_OPEN.value
    manager.create_position(position)
    with pytest.raises(ValueError):
        manager.protect_position(
            "pos-1", FakeProtectionAdapter(None), 0.01, 49000, "client-stop"
        )



def test_position_manager_rejects_hedge_child_without_shared_spot_parent():
    store = FakeStore()
    manager = DirectionalPositionManager(store)
    child = _position()
    child.update({
        "position_id": "child-1",
        "risk_group_id": "different-group",
        "strategy_type": "FUTURES_SHORT",
        "exchange": "mexc",
        "market_type": "linear_perpetual",
        "symbol": "BTC/USDT:USDT",
        "side": "SHORT",
        "parent_position_id": "missing-parent",
    })
    with pytest.raises(KeyError):
        manager.create_position(child)


def test_position_manager_rejects_protection_for_wrong_symbol():
    store = FakeStore()
    manager = DirectionalPositionManager(store)
    manager.create_position(_position())
    wrong_symbol = NormalizedProtectiveOrder(
        "stop-3", "ETH/USDT", "stop_market", "sell", 0.01, 49000, True, "open"
    )
    result = manager.protect_position(
        "pos-1", FakeProtectionAdapter(wrong_symbol), 0.01, 49000, "client-stop-3"
    )
    assert not result.protected
    assert result.reason == "protective_order_symbol_mismatch"
    assert store.positions["pos-1"]["status"] == "EMERGENCY_EXIT"



def test_position_manager_reserves_shared_risk_before_entry_pending():
    store = FakeStore()
    manager = DirectionalPositionManager(store)
    position = _position()
    position["status"] = PositionState.RISK_APPROVED.value
    manager.create_position(position)

    class FakeRiskManager:
        def __init__(self):
            self.reservations = []

        def reserve_position(self, **kwargs):
            self.reservations.append(kwargs)
            return True

        def release_position(self, position_id):
            return True

    risk_manager = FakeRiskManager()
    started = manager.reserve_and_start_entry(
        "pos-1", risk_manager, group_budget_usdt=0.5,
        risk_amount_usdt=0.2, notional_usdt=25,
    )
    assert started is True
    assert store.positions["pos-1"]["status"] == "ENTRY_PENDING"
    assert risk_manager.reservations[0]["risk_group_id"] == "pos-1"



def test_position_manager_releases_shared_budget_only_after_closed_state():
    store = FakeStore()
    manager = DirectionalPositionManager(store)
    position = _position()
    position["status"] = PositionState.EXIT_PENDING.value
    position["protection_status"] = "VERIFIED"
    manager.create_position(position)

    class FakeRiskManager:
        def __init__(self):
            self.released = []

        def release_position(self, position_id):
            self.released.append(position_id)
            return True

    risk_manager = FakeRiskManager()
    state = manager.close_position("pos-1", risk_manager, {"exit_reason": "stop"})
    assert state == PositionState.CLOSED
    assert store.positions["pos-1"]["status"] == "CLOSED"
    assert risk_manager.released == ["pos-1"]



def test_protection_supported_defaults_true_for_adapters_without_a_capability_probe():
    # Historic adapters place and verify the stop; only venues that declare the
    # capability are checked up front.
    assert protection_supported(object(), "BTC/USDT") is True


def test_protection_supported_follows_venue_capability_and_fails_closed_on_error():
    class Unsupported:
        def supports_protective_stop(self, symbol):
            return False

    class Broken:
        def supports_protective_stop(self, symbol):
            raise RuntimeError("markets not loaded")

    assert protection_supported(Unsupported(), "ENA/USDT") is False
    assert protection_supported(Broken(), "ENA/USDT") is False


def test_position_manager_cancels_unfilled_entry_and_releases_reservation():
    store = FakeStore()
    manager = DirectionalPositionManager(store)
    position = _position()
    position["status"] = PositionState.ENTRY_PENDING.value
    manager.create_position(position)

    class FakeRiskManager:
        def __init__(self):
            self.released = []

        def release_position(self, position_id):
            self.released.append(position_id)
            return True

    risk_manager = FakeRiskManager()
    state = manager.cancel_position("pos-1", risk_manager, {"reason": "entry_not_filled"})
    assert state == PositionState.CANCELLED
    assert store.positions["pos-1"]["status"] == "CANCELLED"
    assert risk_manager.released == ["pos-1"]
