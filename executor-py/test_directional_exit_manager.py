from types import SimpleNamespace

from directional_exit_manager import DirectionalExitManager
from directional_protection import NormalizedProtectiveOrder
from directional_lifecycle import PositionState
from directional_regime import MarketRegime


class FakeRedis:
    def __init__(self):
        self.values = {}

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value):
        self.values[key] = value


class FakeStore:
    def __init__(self, status="PROTECTED", quantity=1.0):
        self.position = {
            "position_id": "p1", "status": status, "symbol": "BTC/USDT",
            "exchange": "okx", "side": "LONG", "quantity": quantity,
            "entry_price": 100, "pre_entry_base_balance": 0.0, "current_sl": 90, "tp1_price": 108,
            "tp2_price": 115, "tp1_hit": False, "trailing_active": False,
            "exchange_stop_order_id": "stop-old", "realized_pnl_usdt": 0,
            "exit_fee_usdt": 0,
        }
        self.orders = []
        self.events = []
        self.pnl_events = []
        self.unresolved_orders = []

    def load_unresolved_directional_entry_orders(self):
        return list(self.unresolved_orders)

    def load_open_directional_positions(self):
        return [self.position] if self.position["status"] not in ("CLOSED", "CANCELLED") else []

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

    def record_directional_pnl_event(self, **event):
        self.pnl_events.append(event)
        return True


class FakeRisk:
    def release_position(self, position_id):
        return True


class FakeOrderAdapter:
    market_type = "spot"

    def __init__(self, partial_fill=1.0, close_flat=True):
        self.partial_fill = partial_fill
        self.close_flat = close_flat

    def reduce_position(self, symbol, side, quantity, baseline_base_balance=None):
        return SimpleNamespace(
            order_id="tp1-order", client_order_id="tp1", side="sell",
            order_type="market", requested_quantity=quantity,
            filled_quantity=quantity * self.partial_fill, average_price=109,
            status="closed", raw_response={"id": "tp1-order", "fee": {"cost": 0.01, "currency": "USDT"}},
        )

    def close_position(self, symbol, side, quantity, pre_entry_base_balance=None):
        return {"id": "exit-1", "type": "market", "side": "sell",
                "amount": quantity, "filled": quantity, "average": 89,
                "status": "closed", "fee": {"cost": 0.01, "currency": "USDT"}}, self.close_flat


class FakeProtection:
    def __init__(self, cancel_ok=True, place_ok=True):
        self.cancel_ok = cancel_ok
        self.place_ok = place_ok
        self.calls = []
        self.last_order = None

    def cancel_stop_order(self, order_id, symbol):
        self.calls.append(("cancel", order_id))
        return self.cancel_ok

    def place_stop_market(self, symbol, side, quantity, trigger_price, reduce_only, client_order_id):
        self.calls.append(("place", quantity, trigger_price))
        self.last_order = NormalizedProtectiveOrder(
            "stop-new", symbol, "stop_market", side, quantity,
            trigger_price, reduce_only, "open",
        ) if self.place_ok else None
        return self.last_order

    def fetch_stop_order(self, order_id, symbol):
        return self.last_order


def _manager(status="PROTECTED", quantity=1.0, partial_fill=1.0, cancel_ok=True, place_ok=True, close_flat=True):
    store = FakeStore(status, quantity)
    position_manager = __import__("directional_position_manager").DirectionalPositionManager(store)
    order_adapter = FakeOrderAdapter(partial_fill, close_flat)
    protection = FakeProtection(cancel_ok, place_ok)
    redis = FakeRedis()
    manager = DirectionalExitManager(
        store, position_manager, FakeRisk(), order_adapter, protection, redis,
        stop_buffer_atr=0.5, quantity_step=0.01, minimum_quantity=0.01,
        tp1_fraction=0.5, clock_ms=lambda: 123000000000,
    )
    return manager, store, protection, redis


def test_tp1_partial_close_updates_quantity_and_reprotects_remaining_position():
    manager, store, protection, redis = _manager()
    result = manager.process_update(
        "p1", 109, MarketRegime.BULLISH_STRONG, 2, 100, 110
    )
    assert result.status == "TRAILING"
    assert result.quantity == 0.5
    assert result.remaining_quantity == 0.5
    assert store.position["quantity"] == 0.5
    assert store.position["tp1_hit"] is True
    assert store.position["trailing_active"] is True
    assert store.position["exchange_stop_order_id"] == "stop-new"
    assert len(store.pnl_events) == 1
    assert [call[0] for call in protection.calls] == ["cancel", "place"]


def test_tp1_does_not_reduce_if_existing_stop_cannot_be_cancelled():
    manager, store, protection, redis = _manager(cancel_ok=False)
    result = manager.process_update(
        "p1", 109, MarketRegime.BULLISH_STRONG, 2, 100, 110
    )
    assert result.status == "PROTECTED"
    assert result.quantity == 0
    assert store.position["quantity"] == 1
    assert redis.get("core:kill_switch") == "true"


def test_trailing_stop_only_tightens_and_full_exit_releases_position():
    manager, store, protection, redis = _manager(status="TRAILING")
    store.position["tp1_hit"] = True
    store.position["trailing_active"] = True
    result = manager.process_update(
        "p1", 109, MarketRegime.BULLISH_STRONG, 2, 104, 110
    )
    assert result.status == "TRAILING"
    assert store.position["current_sl"] == 103

    result = manager.process_update(
        "p1", 116, MarketRegime.BULLISH_STRONG, 2, 104, 110
    )
    assert result.status == "CLOSED"
    assert store.position["status"] == "CLOSED"
    assert store.position["quantity"] == 0


def test_thesis_invalidation_exits_and_unverified_close_keeps_emergency_state():
    manager, store, protection, redis = _manager(close_flat=False)
    result = manager.process_update(
        "p1", 105, MarketRegime.BEARISH_STRONG, 2, 100, 110
    )
    assert result.status == "EMERGENCY_EXIT"
    assert store.position["status"] == "EMERGENCY_EXIT"
    assert redis.get("core:kill_switch") == "true"



def test_emergency_exit_retry_closes_position_and_releases_budget():
    manager, store, protection, redis = _manager(status="EMERGENCY_EXIT")
    result = manager.retry_emergency_exit("p1")
    assert result.status == "CLOSED"
    assert store.position["status"] == "CLOSED"
    assert store.position["quantity"] == 0


def test_emergency_exit_retry_waits_for_unknown_entry_order_resolution():
    manager, store, protection, redis = _manager(status="EMERGENCY_EXIT")
    store.unresolved_orders = [{
        "position_id": "p1", "client_order_id": "dir-unknown",
        "status": "SUBMISSION_UNKNOWN",
    }]
    result = manager.retry_emergency_exit("p1")
    assert result.status == "EMERGENCY_EXIT"
    assert result.reason == "entry_submission_still_unresolved"
    assert store.position["status"] == "EMERGENCY_EXIT"
    assert store.position["quantity"] == 1.0
    assert redis.get("core:kill_switch") == "true"
    assert store.orders == []

def _manager_with_funding(funding_value, market_type="linear_perpetual"):
    store = FakeStore("TRAILING", 1.0)
    store.position["market_type"] = market_type
    store.position["opened_at_ms"] = 1_000_000
    position_manager = __import__("directional_position_manager").DirectionalPositionManager(store)
    manager = DirectionalExitManager(
        store, position_manager, FakeRisk(), FakeOrderAdapter(), FakeProtection(), FakeRedis(),
        stop_buffer_atr=0.5, quantity_step=0.01, minimum_quantity=0.01,
        tp1_fraction=0.5, clock_ms=lambda: 123000000000,
        funding_provider=lambda position, opened, closed: funding_value,
    )
    return manager, store

def test_full_exit_records_entry_and_exit_fees_and_funding_as_verified():
    manager, store = _manager_with_funding(0.25)
    store.position["entry_fee_usdt"] = 0.10
    store.position["tp1_hit"] = True
    store.position["trailing_active"] = True
    result = manager.process_update("p1", 116, MarketRegime.BULLISH_STRONG, 2, 104, 110)
    assert result.status == "CLOSED"
    # gross = (89 - 100) * 1 = -11; exit fee 0.01; funding +0.25
    assert abs(store.position["realized_pnl_usdt"] - (-11 - 0.01 + 0.25)) < 1e-9
    assert abs(store.position["exit_fee_usdt"] - 0.01) < 1e-9
    assert abs(store.position["funding_usdt"] - 0.25) < 1e-9
    assert store.position["pnl_status"] == "VERIFIED"
    assert store.pnl_events[-1]["pnl_status"] == "VERIFIED"
    assert store.pnl_events[-1]["funding_usdt"] == 0.25

def test_futures_exit_without_funding_provider_stays_incomplete():
    manager, store = _manager_with_funding(None)
    store.position["tp1_hit"] = True
    store.position["trailing_active"] = True
    result = manager.process_update("p1", 116, MarketRegime.BULLISH_STRONG, 2, 104, 110)
    assert result.status == "CLOSED"
    assert store.position["pnl_status"] == "INCOMPLETE"
    assert store.pnl_events[-1]["pnl_status"] == "INCOMPLETE"

def test_spot_exit_has_no_funding_and_can_be_verified():
    manager, store = _manager_with_funding(None, market_type="spot")
    store.position["tp1_hit"] = True
    store.position["trailing_active"] = True
    result = manager.process_update("p1", 116, MarketRegime.BULLISH_STRONG, 2, 104, 110)
    assert result.status == "CLOSED"
    assert store.position["pnl_status"] == "VERIFIED"
    assert store.position["funding_usdt"] == 0.0

def test_partial_tp1_does_not_double_count_fees_or_pnl():
    manager, store = _manager_with_funding(0.0, market_type="spot")
    result = manager.process_update("p1", 109, MarketRegime.BULLISH_STRONG, 2, 100, 110)
    assert result.status == "TRAILING"
    # One TP1 event only; fee counted once.
    assert len(store.pnl_events) == 1
    assert abs(store.position["exit_fee_usdt"] - 0.01) < 1e-9
    # gross for 0.5 @ 109 from 100 = 4.5, minus 0.01 fee
    assert abs(store.position["realized_pnl_usdt"] - (4.5 - 0.01)) < 1e-9
