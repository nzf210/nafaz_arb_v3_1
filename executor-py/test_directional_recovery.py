from directional_protection import NormalizedProtectiveOrder
from directional_reconcile import (
    DirectionalReconciler, ExchangePosition,
)
from directional_recovery import DirectionalRecovery


class FakeRedis:
    def __init__(self):
        self.values = {}

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value):
        self.values[key] = value
        return True


class FakeStore:
    def __init__(self, position):
        self.positions = [dict(position)]
        self.events = []
        self.orders = []

    def load_unresolved_directional_entry_orders(self):
        return list(self.orders)

    def load_open_directional_positions(self):
        return [p for p in self.positions if p["status"] != "CLOSED"]

    def update_directional_position(self, position_id, updates):
        for position in self.positions:
            if position["position_id"] == position_id:
                position.update(updates)
                return True
        return False

    def record_directional_event(self, position_id, event_type, payload):
        self.events.append((position_id, event_type, payload))
        return True


class FakeExchangeProvider:
    def __init__(self, positions, stop_order=None, error=None, stop_error=None):
        self.positions = positions
        self.stop_order = stop_order
        self.error = error
        self.stop_error = stop_error

    def fetch_positions(self, exchange, symbol, baseline_base_balance=None):
        if self.error:
            raise RuntimeError(self.error)
        return self.positions

    def fetch_stop_order(self, exchange, order_id, symbol):
        if self.error or self.stop_error:
            raise RuntimeError(self.error or self.stop_error)
        return self.stop_order


def _position():
    return {
        "position_id": "pos-1",
        "exchange": "okx",
        "symbol": "BTC/USDT",
        "side": "LONG",
        "status": "PROTECTED",
        "quantity": 0.01,
        "initial_sl": 49000,
        "current_sl": 49000,
        "exchange_stop_order_id": "stop-1",
        "protection_status": "VERIFIED",
    }


def _stop():
    return NormalizedProtectiveOrder(
        "stop-1", "BTC/USDT", "stop_market", "sell", 0.01, 49000, True, "open"
    )


def test_directional_recovery_accepts_matching_position_and_verified_stop():
    store = FakeStore(_position())
    redis = FakeRedis()
    provider = FakeExchangeProvider([ExchangePosition("BTC/USDT", "LONG", 0.01)], _stop())
    reconciler = DirectionalReconciler(store, redis, provider)
    report = DirectionalRecovery(reconciler, store).recover()
    assert report.ready_for_new_entries is True
    assert report.open_positions_checked == 1
    assert report.issues == []


def test_directional_recovery_halts_entries_on_quantity_drift():
    store = FakeStore(_position())
    redis = FakeRedis()
    provider = FakeExchangeProvider([ExchangePosition("BTC/USDT", "LONG", 0.005)], _stop())
    report = DirectionalRecovery(DirectionalReconciler(store, redis, provider), store).recover()
    assert report.ready_for_new_entries is False
    assert report.issues[0].issue_type == "POSITION_QUANTITY_DRIFT"
    assert redis.get("core:kill_switch") == "true"
    assert store.positions[0]["status"] == "EMERGENCY_EXIT"


def test_directional_recovery_halts_entries_if_exchange_state_is_unavailable():
    store = FakeStore(_position())
    redis = FakeRedis()
    provider = FakeExchangeProvider([], error="exchange timeout")
    report = DirectionalRecovery(DirectionalReconciler(store, redis, provider), store).recover()
    assert report.ready_for_new_entries is False
    assert report.issues[0].issue_type == "EXCHANGE_POSITION_UNAVAILABLE"
    assert redis.get("core:kill_switch") == "true"
    # A transient venue/network failure must not flip a protected position to
    # EMERGENCY_EXIT; otherwise it is market-closed when the network returns.
    assert store.positions[0]["status"] == "PROTECTED"
    assert store.positions[0]["protection_status"] == "VERIFIED"


def test_directional_recovery_does_not_flip_on_unreadable_stop():
    store = FakeStore(_position())
    redis = FakeRedis()
    provider = FakeExchangeProvider(
        [ExchangePosition("BTC/USDT", "LONG", 0.01)], _stop(), stop_error="timeout"
    )
    report = DirectionalRecovery(DirectionalReconciler(store, redis, provider), store).recover()
    assert report.ready_for_new_entries is False
    assert report.issues[0].issue_type == "PROTECTIVE_STOP_UNAVAILABLE"
    assert redis.get("core:kill_switch") == "true"
    assert store.positions[0]["status"] == "PROTECTED"
    assert store.positions[0]["protection_status"] == "VERIFIED"


def test_directional_recovery_halts_entries_if_stop_is_missing_or_wrong():
    store = FakeStore(_position())
    redis = FakeRedis()
    wrong_stop = NormalizedProtectiveOrder(
        "stop-1", "BTC/USDT", "stop_market", "buy", 0.01, 49000, True, "open"
    )
    provider = FakeExchangeProvider([ExchangePosition("BTC/USDT", "LONG", 0.01)], wrong_stop)
    report = DirectionalRecovery(DirectionalReconciler(store, redis, provider), store).recover()
    assert report.ready_for_new_entries is False
    assert report.issues[0].issue_type == "PROTECTIVE_STOP_INVALID"
    assert store.positions[0]["status"] == "EMERGENCY_EXIT"


def test_directional_recovery_does_not_clear_a_manual_kill_switch():
    store = FakeStore(_position())
    redis = FakeRedis()
    redis.set("core:kill_switch", "true")
    redis.set("core:kill_switch_reason", "manual:operator")
    provider = FakeExchangeProvider([ExchangePosition("BTC/USDT", "LONG", 0.01)], _stop())
    report = DirectionalRecovery(DirectionalReconciler(store, redis, provider), store).recover()
    assert report.ready_for_new_entries is False
    assert redis.get("core:kill_switch") == "true"
    assert redis.get("core:kill_switch_reason") == "manual:operator"



def test_directional_recovery_does_not_overwrite_other_automatic_kill_switch_reason():
    store = FakeStore(_position())
    redis = FakeRedis()
    redis.set("core:kill_switch", "true")
    redis.set("core:kill_switch_reason", "auto:position_reconciliation_drift")
    provider = FakeExchangeProvider(
        [ExchangePosition("BTC/USDT", "LONG", 0.005)], _stop()
    )
    report = DirectionalRecovery(DirectionalReconciler(store, redis, provider), store).recover()
    assert not report.ready_for_new_entries
    assert redis.get("core:kill_switch") == "true"
    assert redis.get("core:kill_switch_reason") == "auto:position_reconciliation_drift"



def test_directional_recovery_halts_on_unresolved_entry_order_even_without_known_fill():
    store = FakeStore(_position())
    store.orders = [{
        "position_id": "pos-1", "exchange": "okx", "symbol": "BTC/USDT",
        "exchange_order_id": None, "status": "SUBMISSION_UNKNOWN",
    }]
    redis = FakeRedis()
    provider = FakeExchangeProvider([ExchangePosition("BTC/USDT", "LONG", 0.01)], _stop())
    report = DirectionalRecovery(DirectionalReconciler(store, redis, provider), store).recover()
    assert not report.ready_for_new_entries
    assert any(issue.issue_type == "ENTRY_ORDER_UNRESOLVED" for issue in report.issues)
    assert redis.get("core:kill_switch") == "true"


def test_directional_recovery_skips_zero_quantity_position_without_fetching_exchange():
    """Stuck EMERGENCY_EXIT position with quantity=0 should be skipped before exchange fetch."""
    pos = _position()
    pos["quantity"] = 0.0
    pos["status"] = "EMERGENCY_EXIT"
    pos["protection_status"] = "VERIFIED"
    store = FakeStore(pos)
    redis = FakeRedis()
    # Provider would raise error if fetch_positions is called
    provider = FakeExchangeProvider([], error="exchange timeout")
    report = DirectionalRecovery(DirectionalReconciler(store, redis, provider), store).recover()
    assert report.ready_for_new_entries is True
    assert report.issues == []
    assert redis.get("core:kill_switch") != "true"


def test_reconcile_skips_positions_on_decommissioned_venues():
    position = _position()
    position["market_type"] = "linear_perpetual"
    position["exchange"] = "mexc"
    store = FakeStore(position)
    redis = FakeRedis()
    provider = FakeExchangeProvider([], error="mexc unreachable")
    reconciler = DirectionalReconciler(
        store, redis, provider, active_routes={("okx", "spot")},
    )
    issues = reconciler.reconcile()
    assert issues == []
    assert store.positions[0]["status"] == "PROTECTED"
    assert redis.get("core:kill_switch") is None


def test_reconcile_treats_sub_micro_rounding_dust_as_matching():
    # OKX spot: balance held 1.0292697 base while the tracked net quantity was
    # venue-quantized to 1.029269; a 7e-7 difference is rounding, not drift.
    position = _position()
    position["market_type"] = "linear_perpetual"
    position["quantity"] = 0.01
    dusty = ExchangePosition("BTC/USDT", "LONG", 0.0100005)
    store = FakeStore(position)
    redis = FakeRedis()
    provider = FakeExchangeProvider([dusty], _stop())
    report = DirectionalRecovery(DirectionalReconciler(store, redis, provider), store).recover()
    assert report.ready_for_new_entries is True
    assert report.issues == []


def test_reconcile_accepts_stop_quantity_rounded_down_to_venue_step():
    position = _position()
    position["market_type"] = "linear_perpetual"
    short_stop = NormalizedProtectiveOrder(
        "stop-1", "BTC/USDT", "stop_market", "sell", 0.0099995, 49000, True, "open"
    )
    store = FakeStore(position)
    redis = FakeRedis()
    provider = FakeExchangeProvider([ExchangePosition("BTC/USDT", "LONG", 0.01)], short_stop)
    report = DirectionalRecovery(DirectionalReconciler(store, redis, provider), store).recover()
    assert report.ready_for_new_entries is True
    assert report.issues == []

def test_recovery_clears_stale_reconciliation_loop_halt_when_reconcile_is_clean():
    # Deploy teardown killed postgres while the loop was mid-cycle; the halt
    # survived in Redis and blocked entries on the next process (live 2026-12-17).
    store = FakeStore(_position())
    redis = FakeRedis()
    redis.set("core:kill_switch", "true")
    redis.set("core:kill_switch_reason", "auto:directional_monitor:reconciliation_loop_failed")
    provider = FakeExchangeProvider([ExchangePosition("BTC/USDT", "LONG", 0.01)], _stop())
    reconciler = DirectionalReconciler(store, redis, provider)
    report = DirectionalRecovery(reconciler, store).recover()
    assert report.ready_for_new_entries is True
    assert redis.get("core:kill_switch") == "false"
    assert redis.get("core:kill_switch_reason") == ""


def test_recovery_keeps_reconciliation_loop_halt_while_issues_remain():
    store = FakeStore(_position())
    redis = FakeRedis()
    redis.set("core:kill_switch", "true")
    redis.set("core:kill_switch_reason", "auto:directional_monitor:reconciliation_loop_failed")
    provider = FakeExchangeProvider([ExchangePosition("BTC/USDT", "LONG", 0.005)], _stop())
    reconciler = DirectionalReconciler(store, redis, provider)
    report = DirectionalRecovery(reconciler, store).recover()
    assert report.ready_for_new_entries is False
    assert redis.get("core:kill_switch") == "true"
    assert redis.get("core:kill_switch_reason") == "auto:directional_monitor:reconciliation_loop_failed"


def test_recovery_does_not_clear_unrelated_position_monitor_halt():
    store = FakeStore(_position())
    redis = FakeRedis()
    redis.set("core:kill_switch", "true")
    redis.set("core:kill_switch_reason", "auto:directional_monitor:position_monitor_scan_failed:boom")
    provider = FakeExchangeProvider([ExchangePosition("BTC/USDT", "LONG", 0.01)], _stop())
    reconciler = DirectionalReconciler(store, redis, provider)
    report = DirectionalRecovery(reconciler, store).recover()
    assert report.ready_for_new_entries is False
    assert redis.get("core:kill_switch") == "true"
    assert redis.get("core:kill_switch_reason") == "auto:directional_monitor:position_monitor_scan_failed:boom"
    assert reconciler.kill_switch_reason() == "auto:directional_monitor:position_monitor_scan_failed:boom"

def test_relative_tolerance_absorbs_venue_rounding_but_not_real_drift():
    # Live 2026-12-18: tracked 0.28563 vs exchange 0.28563408 is amount
    # rounding, not exposure drift, and used to force an emergency exit.
    store = FakeStore(_position())
    provider = FakeExchangeProvider(
        [ExchangePosition("BTC/USDT", "LONG", 0.01000014)], _stop()
    )
    reconciler = DirectionalReconciler(
        store, FakeRedis(), provider, relative_quantity_tolerance=1e-4,
    )
    assert reconciler.reconcile() == []

    # A vanished or partially filled position is orders of magnitude bigger.
    store = FakeStore(_position())
    provider = FakeExchangeProvider([ExchangePosition("BTC/USDT", "LONG", 0.005)], _stop())
    reconciler = DirectionalReconciler(
        store, FakeRedis(), provider, relative_quantity_tolerance=1e-4,
    )
    issues = reconciler.reconcile()
    assert issues[0].issue_type == "POSITION_QUANTITY_DRIFT"
