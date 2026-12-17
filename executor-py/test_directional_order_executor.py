from types import SimpleNamespace

import pytest
import re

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
        self.pnl_events = []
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

    def record_directional_pnl_event(self, **event):
        self.pnl_events.append(event)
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
        self.close_calls = []
        self.entry_client_ids = []

    def fetch_spot_base_balance(self, symbol):
        return 0.0

    def place_entry(self, symbol, side, quantity, plan, client_order_id):
        self.entry_client_ids.append(client_order_id)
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
        self.close_calls.append((symbol, position_side, quantity))
        return {"id": "emergency-1", "type": "market", "side": "sell",
                "amount": quantity, "filled": quantity, "status": "closed"}, self.close_flat


class FakeProtectionAdapter:
    def __init__(self, valid=True):
        self.valid = valid
        self.client_ids = []

    def place_stop_market(self, symbol, side, quantity, trigger_price, reduce_only, client_order_id):
        self.client_ids.append(client_order_id)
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


def test_spot_entry_is_refused_when_venue_cannot_hold_a_trigger_stop():
    executor, store, risk, adapter, redis = _executor()
    executor.protection_adapter.supports_protective_stop = lambda symbol: False
    result = executor.execute(
        _signal(), "mexc", "ENA/USDT", 0.01, 1.0, 0.2, 50, _plan()
    )
    assert result.status == "CANCELLED"
    assert result.reason == "protective_stop_unsupported"
    # Nothing was reserved, created, or sent to the venue.
    assert store.positions == {}
    assert store.orders == []
    assert risk.released == []
    assert redis.get("core:kill_switch") is None


def test_entry_and_stop_client_ids_are_exchange_safe():
    executor, store, risk, adapter, redis = _executor()
    result = executor.execute(
        _signal(), "okx", "BTC/USDT", 0.01, 1.0, 0.2, 50, _plan()
    )
    assert result.status == "PROTECTED"
    client_ids = adapter.entry_client_ids + executor.protection_adapter.client_ids
    assert client_ids
    for value in client_ids:
        # OKX rejects anything but alphanumerics up to 32 characters.
        assert re.fullmatch(r"[a-z0-9]{1,32}", value), value


def test_directional_order_executor_opens_and_protects_single_leg_position():
    executor, store, risk, adapter, redis = _executor()
    captured = {}
    store.record_directional_feature_snapshot = (
        lambda position_id, snapshot: captured.update(
            {"position_id": position_id, "snapshot": snapshot}
        ) or True
    )
    result = executor.execute(
        _signal(), "okx", "BTC/USDT", 0.01, 1.0, 0.2, 50, _plan()
    )
    assert result.status == "PROTECTED"
    position = store.positions[result.position_id]
    assert position["status"] == "PROTECTED"
    assert position["quantity"] == 0.01
    assert position["protection_status"] == "VERIFIED"
    assert redis.get("core:kill_switch") is None
    assert captured["position_id"] == result.position_id
    assert captured["snapshot"]["symbol"] == "BTC/USDT"
    assert captured["snapshot"]["execution"]["order_type"] == "MARKET"


def test_feature_snapshot_failure_never_blocks_a_live_entry():
    executor, store, risk, adapter, redis = _executor()

    def fail_snapshot(position_id, snapshot):
        raise RuntimeError("research table unavailable")

    store.record_directional_feature_snapshot = fail_snapshot
    result = executor.execute(
        _signal(), "okx", "BTC/USDT", 0.01, 1.0, 0.2, 50, _plan()
    )
    assert result.status == "PROTECTED"
    assert store.positions[result.position_id]["status"] == "PROTECTED"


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


def test_directional_order_executor_emergency_closes_partial_fill_if_entry_order_remains_open():
    order = NormalizedEntryOrder(
        "entry-open", "BTC/USDT", "buy", "limit", 0.01, 0.002,
        50000, "open", "cid-open", {"status": "open"},
    )
    executor, store, risk, adapter, redis = _executor(order=order, cancel_final="open")
    result = executor.execute(
        _signal(), "okx", "BTC/USDT", 0.01, 1.0, 0.2, 50,
        ExecutionPlan(True, "LIMIT", "BUY", 0.01, 49900, "passive_limit"),
    )
    # A partial fill exists and the cancel could not be confirmed, so the
    # executor must close the real exposure instead of leaving it unprotected.
    assert result.status == "CLOSED"
    assert result.close_verified is True
    assert redis.get("core:kill_switch") == "true"
    assert store.positions[result.position_id]["status"] == "CLOSED"
    # The close flattened the whole tracked quantity.
    assert store.positions[result.position_id]["quantity"] == 0.0


def test_directional_order_executor_emergency_closes_if_protection_fails():
    executor, store, risk, adapter, redis = _executor(protection=False)
    result = executor.execute(
        _signal(), "okx", "BTC/USDT", 0.01, 1.0, 0.2, 50, _plan()
    )
    assert result.status == "CLOSED"
    assert result.close_verified is True
    assert store.positions[result.position_id]["status"] == "CLOSED"
    assert risk.released == [result.position_id]


def test_emergency_close_records_verified_pnl_instead_of_leaving_null():
    order = NormalizedEntryOrder(
        "entry-fee", "BTC/USDT", "buy", "market", 0.01, 0.01, 50000, "closed",
        "cid-fee", {
            "status": "closed",
            "fee": {"cost": 0.005, "currency": "USDT"},
            "fees": [{"cost": 0.005, "currency": "USDT"}],
        },
    )
    executor, store, risk, adapter, redis = _executor(
        order=order, protection=False
    )
    adapter.close_position = lambda symbol, side, quantity, pre_entry_base_balance=None: (
        {
            "id": "emergency-fee", "type": "market", "side": "sell",
            "amount": quantity, "filled": quantity, "average": 49900,
            "status": "closed",
            "fee": {"cost": 0.01, "currency": "USDT"},
            "fees": [{"cost": 0.01, "currency": "USDT"}],
        },
        True,
    )
    result = executor.execute(
        _signal(), "okx", "BTC/USDT", 0.01, 1.0, 0.2, 50, _plan()
    )
    assert result.status == "CLOSED"
    position = store.positions[result.position_id]
    assert position["quantity"] == 0.0
    assert position["last_exit_price"] == 49900
    # LONG 0.01 from 50000 to 49900 = -1.0 gross, minus 0.005 entry fee
    # and 0.01 exit fee.
    assert abs(position["realized_pnl_usdt"] - (-1.015)) < 1e-9
    assert position["entry_fee_in_realized"] is True
    assert position["pnl_status"] == "VERIFIED"
    assert len(store.pnl_events) == 1
    assert store.pnl_events[0]["exchange_order_id"] == "emergency-fee"
    assert store.pnl_events[0]["pnl_status"] == "VERIFIED"
    assert abs(store.pnl_events[0]["fee_usdt"] - 0.015) < 1e-9


def test_emergency_close_without_a_price_still_records_estimated_pnl():
    executor, store, risk, adapter, redis = _executor(protection=False)
    result = executor.execute(
        _signal(), "okx", "BTC/USDT", 0.01, 1.0, 0.2, 50, _plan()
    )
    assert result.status == "CLOSED"
    # The close order had no exit price/fee, so PnL is estimated (INCOMPLETE
    # due to unknown fee) but still recorded instead of staying NULL.
    assert len(store.pnl_events) == 1
    assert store.pnl_events[0]["pnl_status"] == "INCOMPLETE"
    assert store.positions[result.position_id]["pnl_status"] == "INCOMPLETE"
    assert store.positions[result.position_id]["realized_pnl_usdt"] is not None
    estimated = [payload for _, kind, payload in store.events
                 if kind == "EMERGENCY_CLOSE_PNL_ESTIMATED"]
    assert len(estimated) == 1
    assert not [payload for _, kind, payload in store.events
                if kind == "EMERGENCY_CLOSE_PNL_UNAVAILABLE"]


class LinearFakeOrderAdapter(FakeOrderAdapter):
    market_type = "linear_perpetual"

    def _order_amount_to_base(self, symbol, amount):
        return amount * 0.1

    def close_position(self, symbol, position_side, quantity, pre_entry_base_balance=None):
        self.close_calls.append((symbol, position_side, quantity))
        return {
            "id": "em-fut", "type": "market", "side": "buy",
            "amount": 1, "filled": 1, "average": 99, "status": "closed",
            "fee": {"cost": 0.01, "currency": "USDT"},
            "fees": [{"cost": 0.01, "currency": "USDT"}],
        }, True


def test_futures_emergency_close_converts_contracts_and_uses_funding_provider():
    store = FakeStore()
    manager = __import__("directional_position_manager").DirectionalPositionManager(store)
    risk = FakeRiskManager()
    adapter = LinearFakeOrderAdapter(order=NormalizedEntryOrder(
        "entry-fut", "BTC/USDT:USDT", "sell", "market", 0.1, 0.1, 100,
        "closed", "cid-fut", {
            "status": "closed",
            "fee": {"cost": 0.005, "currency": "USDT"},
            "fees": [{"cost": 0.005, "currency": "USDT"}],
        },
    ))
    redis = FakeRedis()
    executor = DirectionalOrderExecutor(
        store, manager, risk, adapter, FakeProtectionAdapter(False), redis,
        clock_ms=lambda: 123,
        funding_provider=lambda position, opened, closed: 0.0,
    )
    signal = SimpleNamespace(
        action=DirectionalAction.FUTURES_SHORT,
        initial_stop=101,
        targets=TargetPlan(98, 97, 1.5, 2.0),
        atr_1h_snapshot=1,
        regime=MarketRegime.BULLISH_STRONG,
    )
    result = executor.execute(
        signal, "mexc", "BTC/USDT:USDT", 0.1, 1.0, 0.2, 10,
        ExecutionPlan(True, "MARKET", "SELL", 0.1, None, "liquidity_mode_market"),
    )
    assert result.status == "CLOSED"
    position = store.positions[result.position_id]
    assert position["quantity"] == 0.0
    assert position["last_exit_price"] == 99
    # SHORT 0.1 from 100 to 99 = +0.1 gross, minus 0.005 entry fee
    # and 0.01 exit fee.
    assert abs(position["realized_pnl_usdt"] - 0.085) < 1e-9
    assert position["entry_fee_in_realized"] is True
    assert position["pnl_status"] == "VERIFIED"
    assert len(store.pnl_events) == 1
    assert store.pnl_events[0]["pnl_status"] == "VERIFIED"
    assert store.pnl_events[0]["funding_usdt"] == 0.0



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
    # Closing the overfill flattens the position.
    assert store.positions[result.position_id]["quantity"] == 0.0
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

class ClientIdLookupAdapter(FakeOrderAdapter):
    def __init__(self, resolved_order, raises=False):
        super().__init__()
        self.resolved_order = resolved_order
        self.raises = raises
        self.lookups = []
        self.cancels = []

    def fetch_order_by_client_id(self, client_order_id, symbol, requested_quantity):
        self.lookups.append(client_order_id)
        if self.raises:
            raise RuntimeError("lookup failed")
        return self.resolved_order

    def cancel_entry(self, order_id, symbol):
        self.cancels.append(order_id)
        return self.resolved_order

def _unresolved_record(order_status="SUBMISSION_UNKNOWN", client_order_id="dir-unknown"):
    return {
        "position_id": "pos-1", "exchange": "okx", "symbol": "BTC/USDT",
        "order_role": "ENTRY", "side": "buy", "order_type": "market",
        "requested_qty": 0.01, "filled_qty": 0.0, "reduce_only": False,
        "status": order_status, "client_order_id": client_order_id,
    }

def _store_with_unresolved(record):
    store = FakeStore()
    # A SUBMISSION_UNKNOWN entry is still awaiting its first confirmed state:
    # the position sits in ENTRY_PENDING until resolution.
    store.positions[record["position_id"]] = {
        "position_id": record["position_id"], "status": "ENTRY_PENDING",
        "quantity": 0.0, "risk_budget_usdt": 1.0, "reserved_risk_usdt": 0.2,
        "notional_usdt": 10.0,
    }
    store.orders.append(record)
    return store

def _shim(store, adapter):
    import redis as _redis
    from directional_position_manager import DirectionalPositionManager
    return DirectionalOrderExecutor(
        store, DirectionalPositionManager(store), FakeRiskManager(), adapter,
        FakeProtectionAdapter(), FakeRedis(), clock_ms=lambda: 123,
    )

def test_unknown_entry_resolved_filled_persists_exposure_without_resubmission():
    filled = NormalizedEntryOrder(
        "entry-9", "BTC/USDT", "buy", "market", 0.01, 0.01, 50000, "closed",
        "dir-unknown", {"status": "closed"},
    )
    adapter = ClientIdLookupAdapter(filled)
    store = _store_with_unresolved(_unresolved_record())
    executor = _shim(store, adapter)
    outcome = executor.resolve_unknown_entry(store.orders[0])
    assert outcome == "RESOLVED_FILLED_PROTECTION_PENDING"
    assert adapter.lookups == ["dir-unknown"]
    assert store.positions["pos-1"]["quantity"] == 0.01
    assert store.positions["pos-1"]["status"] == "POSITION_OPEN"
    # No new entry order was ever submitted: only the resolved record is upserted.
    entry_records = [o for o in store.orders if o["order_role"] == "ENTRY"]
    assert all(o["client_order_id"] == "dir-unknown" for o in entry_records)

def test_unknown_entry_resolved_rejected_releases_budget():
    rejected = NormalizedEntryOrder(
        "entry-9", "BTC/USDT", "buy", "market", 0.01, 0.0, None, "rejected",
        "dir-unknown", {"status": "rejected"},
    )
    adapter = ClientIdLookupAdapter(rejected)
    store = _store_with_unresolved(_unresolved_record())
    executor = _shim(store, adapter)
    outcome = executor.resolve_unknown_entry(store.orders[0])
    assert outcome == "RESOLVED_REJECTED"
    assert store.positions["pos-1"]["status"] == "CANCELLED"

def test_unknown_entry_still_open_is_cancelled_and_verified():
    open_order = NormalizedEntryOrder(
        "entry-9", "BTC/USDT", "buy", "market", 0.01, 0.0, None, "open",
        "dir-unknown", {"status": "open"},
    )
    final = NormalizedEntryOrder(
        "entry-9", "BTC/USDT", "buy", "market", 0.01, 0.0, None, "canceled",
        "dir-unknown", {"status": "canceled"},
    )
    adapter = ClientIdLookupAdapter(open_order)
    adapter.resolved_order = open_order
    adapter.fetch_result = final
    def fetch(order_id, symbol, requested):
        return final
    adapter.fetch_order = fetch
    store = _store_with_unresolved(_unresolved_record())
    executor = _shim(store, adapter)
    outcome = executor.resolve_unknown_entry(store.orders[0])
    assert outcome == "RESOLVED_REJECTED"
    assert adapter.cancels == ["entry-9"]
    assert store.positions["pos-1"]["status"] == "CANCELLED"

def test_unknown_entry_unresolvable_stays_fail_closed():
    adapter = ClientIdLookupAdapter(None)
    store = _store_with_unresolved(_unresolved_record())
    executor = _shim(store, adapter)
    outcome = executor.resolve_unknown_entry(store.orders[0])
    assert outcome == "UNRESOLVED"
    assert store.positions["pos-1"]["status"] == "ENTRY_PENDING"

def test_unknown_entry_lookup_error_stays_fail_closed():
    adapter = ClientIdLookupAdapter(None, raises=True)
    store = _store_with_unresolved(_unresolved_record())
    executor = _shim(store, adapter)
    outcome = executor.resolve_unknown_entry(store.orders[0])
    assert outcome == "UNRESOLVED"
    assert store.positions["pos-1"]["status"] == "ENTRY_PENDING"

def test_unknown_entry_partial_fill_restores_actual_exposure():
    partial = NormalizedEntryOrder(
        "entry-9", "BTC/USDT", "buy", "market", 0.01, 0.006, 50000, "closed",
        "dir-unknown", {"status": "closed"},
    )
    adapter = ClientIdLookupAdapter(partial)
    store = _store_with_unresolved(_unresolved_record())
    executor = _shim(store, adapter)
    outcome = executor.resolve_unknown_entry(store.orders[0])
    assert outcome == "RESOLVED_FILLED_PROTECTION_PENDING"
    assert abs(store.positions["pos-1"]["quantity"] - 0.006) < 1e-12
    assert store.positions["pos-1"]["status"] == "POSITION_OPEN"


def _executor_with_store(store, order=None, protection=True, close_flat=True):
    from directional_position_manager import DirectionalPositionManager
    adapter = FakeOrderAdapter(order, close_flat)
    redis = FakeRedis()
    executor = DirectionalOrderExecutor(
        store, DirectionalPositionManager(store), FakeRiskManager(), adapter,
        FakeProtectionAdapter(protection), redis, clock_ms=lambda: 123,
    )
    return executor, adapter, redis


def test_entry_audit_persistence_failure_does_not_abandon_a_filled_position():
    class EntryRecordFailingStore(FakeStore):
        def upsert_directional_order(self, order):
            if order.get("order_role") == "ENTRY":
                raise RuntimeError("simulated side check violation")
            return super().upsert_directional_order(order)

    store = EntryRecordFailingStore()
    executor, adapter, redis = _executor_with_store(store)
    result = executor.execute(
        _signal(), "okx", "BTC/USDT", 0.01, 1.0, 0.2, 50, _plan()
    )
    # The audit insert failed, but the fill was persisted and protected.
    assert result.status == "PROTECTED"
    position = store.positions[result.position_id]
    assert position["quantity"] == 0.01
    assert position["protection_status"] == "VERIFIED"
    assert not any(o["order_role"] == "ENTRY" for o in store.orders)


def test_fill_persistence_failure_emergency_closes_known_exchange_exposure():
    class FillFailingStore(FakeStore):
        def update_directional_position(self, position_id, updates):
            if "entry_price" in updates and updates.get("quantity"):
                return False
            return super().update_directional_position(position_id, updates)

    store = FillFailingStore()
    executor, adapter, redis = _executor_with_store(store)
    result = executor.execute(
        _signal(), "okx", "BTC/USDT", 0.01, 1.0, 0.2, 50, _plan()
    )
    assert adapter.close_calls == [("BTC/USDT", "LONG", 0.01)]
    assert result.status == "CLOSED"
    assert result.close_verified is True
    assert store.positions[result.position_id]["status"] == "CLOSED"
    assert redis.get("core:kill_switch") == "true"


def test_passive_limit_entry_gets_bounded_fill_wait_before_cancel():
    """A resting postOnly entry must be allowed to fill before cancel/verify."""
    class FillingAdapter(FakeOrderAdapter):
        def __init__(self):
            super().__init__()
            self.fetches = 0
            self.cancel_calls = 0

        def place_entry(self, symbol, side, quantity, plan, client_order_id):
            return NormalizedEntryOrder(
                "entry-resting", symbol, side, "limit", quantity, 0.0,
                None, "open", client_order_id, {"status": "open"},
            )

        def fetch_order(self, order_id, symbol, requested_quantity):
            self.fetches += 1
            return NormalizedEntryOrder(
                order_id, symbol, "buy", "limit", requested_quantity,
                requested_quantity, 50000, "closed", "cid-1", {"status": "closed"},
            )

        def cancel_entry(self, order_id, symbol):
            self.cancel_calls += 1
            raise AssertionError("a filled entry must not be cancelled")

    store = FakeStore()
    manager = __import__("directional_position_manager").DirectionalPositionManager(store)
    adapter = FillingAdapter()
    executor = DirectionalOrderExecutor(
        store, manager, FakeRiskManager(True), adapter, FakeProtectionAdapter(True),
        FakeRedis(), clock_ms=lambda: 123,
        entry_fill_wait_seconds=4, fill_poll_interval_seconds=1,
        sleeper=lambda _seconds: None,
    )
    result = executor.execute(
        _signal(), "okx", "BTC/USDT", 0.01, 1.0, 0.2, 50,
        ExecutionPlan(True, "LIMIT", "BUY", 0.01, 49900, "passive_limit"),
    )
    assert result.status == "PROTECTED"
    assert adapter.fetches == 1
    assert adapter.cancel_calls == 0

class OkxRaceProtectionAdapter(FakeProtectionAdapter):
    """OKX rejects reduceOnly with 51205 until the fill shows up as a position."""

    def __init__(self, rejections=1):
        super().__init__(True)
        self.rejections = rejections
        self.attempts = 0

    def place_stop_market(self, symbol, side, quantity, trigger_price, reduce_only, client_order_id):
        self.attempts += 1
        if self.attempts <= self.rejections:
            raise RuntimeError(
                'okx {"code":"1","data":[{"sCode":"51205","sMsg":"Reduce Only is not available."}]}'
            )
        return super().place_stop_market(
            symbol, side, quantity, trigger_price, reduce_only, client_order_id
        )


def _race_executor(rejections):
    store = FakeStore()
    manager = __import__("directional_position_manager").DirectionalPositionManager(store)
    adapter = FakeOrderAdapter()
    protection = OkxRaceProtectionAdapter(rejections)
    executor = DirectionalOrderExecutor(
        store, manager, FakeRiskManager(True), adapter, protection, FakeRedis(),
        clock_ms=lambda: 123,
    )
    return executor, store, adapter, protection


def test_stop_placement_retries_the_okx_reduce_only_position_race(monkeypatch):
    # Live 2026-12-15: a TQQQ entry was emergency-closed one second after the
    # fill because OKX rejected the reduceOnly stop with 51205.
    sleeps = []
    monkeypatch.setattr(
        "directional_position_manager.time.sleep", sleeps.append
    )
    executor, store, adapter, protection = _race_executor(rejections=1)

    result = executor.execute(
        _signal(), "okx", "BTC/USDT", 0.01, 1.0, 0.2, 50, _plan()
    )

    assert result.status == "PROTECTED"
    assert protection.attempts == 2
    assert sleeps == [2.0]
    assert adapter.close_calls == []


def test_stop_placement_gives_up_after_three_okx_race_rejections(monkeypatch):
    monkeypatch.setattr(
        "directional_position_manager.time.sleep", lambda _s: None
    )
    executor, store, adapter, protection = _race_executor(rejections=99)

    result = executor.execute(
        _signal(), "okx", "BTC/USDT", 0.01, 1.0, 0.2, 50, _plan()
    )

    assert protection.attempts == 6
    assert result.status == "CLOSED"


class QuantizingProtectionAdapter(FakeProtectionAdapter):
    """Venue accepts the stop but only at a smaller rounded quantity."""

    def __init__(self):
        super().__init__(True)
        self.placed_quantity = None

    def quantize_quantity(self, symbol, quantity):
        # Idempotent venue-style floor to a 0.0003 step.
        import math as _m
        return _m.floor(quantity / 0.0003) * 0.0003

    def place_stop_market(self, symbol, side, quantity, trigger_price, reduce_only, client_order_id):
        self.placed_quantity = quantity
        return super().place_stop_market(
            symbol, side, quantity, trigger_price, reduce_only, client_order_id
        )


def test_stop_is_placed_at_quantized_quantity_instead_of_failing_verification():
    # Live 2026-12-15: OKX LTC entry was emergency-closed because the stop
    # readback quantity came back smaller than the exact fill quantity.
    store = FakeStore()
    manager = __import__("directional_position_manager").DirectionalPositionManager(store)
    adapter = FakeOrderAdapter()
    protection = QuantizingProtectionAdapter()
    executor = DirectionalOrderExecutor(
        store, manager, FakeRiskManager(True), adapter, protection, FakeRedis(),
        clock_ms=lambda: 123,
    )

    result = executor.execute(
        _signal(), "okx", "LTC/USDT", 0.01, 1.0, 0.2, 50, _plan()
    )

    assert result.status == "PROTECTED"
    assert protection.placed_quantity == pytest.approx(0.0099)
    # Tracked quantity is rounded to the same venue precision so reconcile
    # never sees stop quantity below the DB position quantity.
    assert store.positions[result.position_id]["quantity"] == pytest.approx(0.0099)


def test_protection_failure_report_includes_retry_diagnostics(monkeypatch):
    monkeypatch.setattr("directional_position_manager.time.sleep", lambda _s: None)
    store = FakeStore()
    manager = __import__("directional_position_manager").DirectionalPositionManager(store)
    executor = DirectionalOrderExecutor(
        store, manager, FakeRiskManager(True), FakeOrderAdapter(),
        OkxRaceProtectionAdapter(rejections=99), FakeRedis(), clock_ms=lambda: 123,
    )

    result = executor.execute(_signal(), "okx", "BTC/USDT", 0.01, 1.0, 0.2, 50, _plan())

    failed = [event for event in store.events if event[1] == "PROTECTION_FAILED"]
    assert result.status == "CLOSED"
    assert len(failed) == 1
    error = failed[0][2].get("error") or ""
    assert "attempts=6" in error and "position_contracts=" in error
