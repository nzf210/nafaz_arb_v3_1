"""Tests for definitive rejection handling and stale execution-halt clearing."""

from types import SimpleNamespace

from directional_entry_recovery import resolve_unknown_entry
from directional_execution import ExecutionPlan
from directional_lifecycle import PositionState
from directional_order_executor import DirectionalOrderExecutor
from directional_position_manager import DirectionalPositionManager
from directional_reconcile import DirectionalReconciler
from directional_rejection import (
    is_definitive_rejection,
    is_definitive_rejection_text,
    order_record_is_definitive_rejection,
)
from directional_runtime import build_unresolved_entry_resolver
from directional_regime import DirectionalAction, MarketRegime
from directional_targets import TargetPlan

OKX_PERMISSION_ERROR = (
    'okx {"msg":"This API Key does not have trading permission for the Crypto",'
    '"code":"50123"}'
)


class FakeRedis:
    def __init__(self):
        self.values = {}

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value):
        self.values[key] = value


class FakeRiskManager:
    def __init__(self, allow=True):
        self.allow = allow
        self.released = []

    def reserve_position(self, **kwargs):
        return self.allow

    def release_position(self, position_id):
        self.released.append(position_id)
        return True


class FakeStore:
    def __init__(self):
        self.positions = {}
        self.orders = []
        self.events = []

    def create_directional_position(self, position):
        self.positions[position["position_id"]] = dict(position)
        return True

    def load_open_directional_positions(self):
        return [
            p for p in self.positions.values()
            if p["status"] not in ("CLOSED", "CANCELLED")
        ]

    def update_directional_position(self, position_id, updates):
        self.positions[position_id].update(updates)
        return True

    def record_directional_event(self, position_id, event_type, payload):
        self.events.append((position_id, event_type, payload))
        return True

    def upsert_directional_order(self, order):
        for existing in self.orders:
            if (
                order.get("client_order_id")
                and existing.get("client_order_id") == order["client_order_id"]
            ):
                existing.update(order)
                return True
        self.orders.append(dict(order))
        return True


class PermissionDenied(Exception):
    """Mirrors the ccxt class name used for definitive refusals."""


class FakeOrderAdapter:
    market_type = "spot"

    def __init__(self, error=None):
        self.error = error

    def fetch_spot_base_balance(self, symbol):
        return 0.0

    def place_entry(self, symbol, side, quantity, plan, client_order_id):
        if self.error is not None:
            raise self.error
        raise AssertionError("this adapter only rejects entries")


class FakeProtectionAdapter:
    def place_stop_market(self, *args, **kwargs):
        raise AssertionError("protection must not run for a rejected entry")


def _signal():
    return SimpleNamespace(
        action=DirectionalAction.SPOT_LONG,
        initial_stop=49000,
        targets=TargetPlan(51000, 52000, 1.5, 2.0),
        atr_1h_snapshot=100,
        regime=MarketRegime.BULLISH_STRONG,
    )


def _plan():
    return ExecutionPlan(True, "MARKET", "BUY", 0.01, None, "urgency_market")


def _executor(error):
    store = FakeStore()
    manager = DirectionalPositionManager(store)
    risk = FakeRiskManager()
    redis = FakeRedis()
    executor = DirectionalOrderExecutor(
        store, manager, risk, FakeOrderAdapter(error),
        FakeProtectionAdapter(), redis, clock_ms=lambda: 1,
    )
    return executor, store, risk, redis


# --- classifier -----------------------------------------------------------


def test_classifier_treats_permission_and_auth_errors_as_definitive():
    assert is_definitive_rejection(PermissionDenied(OKX_PERMISSION_ERROR))
    assert is_definitive_rejection(RuntimeError("insufficient balance"))
    assert is_definitive_rejection_text(OKX_PERMISSION_ERROR)
    assert is_definitive_rejection_text('{"code":"50124"}')


def test_classifier_keeps_timeouts_and_network_errors_ambiguous():
    assert not is_definitive_rejection(RuntimeError("request timed out after submission"))
    assert not is_definitive_rejection(ConnectionError("connection reset"))
    assert not is_definitive_rejection_text("gateway unavailable")


def test_order_record_classifier_reads_persisted_raw_response():
    record = {"raw_response": {"error": OKX_PERMISSION_ERROR, "symbol": "BTC/USDT"}}
    assert order_record_is_definitive_rejection(record)
    assert not order_record_is_definitive_rejection(
        {"raw_response": {"error": "request timed out"}}
    )


# --- executor -------------------------------------------------------------


def test_definitive_rejection_cancels_entry_without_halting():
    executor, store, risk, redis = _executor(PermissionDenied(OKX_PERMISSION_ERROR))
    result = executor.execute(
        _signal(), "okx", "BTC/USDT", 0.01, 1.0, 0.2, 50, _plan()
    )
    assert result.status == "CANCELLED"
    assert result.reason.startswith("entry_rejected:")
    assert store.positions[result.position_id]["status"] == "CANCELLED"
    assert store.orders[0]["status"] == "rejected"
    assert risk.released == [result.position_id]
    assert redis.get("core:kill_switch") is None


def test_ambiguous_submission_failure_still_halts_fail_closed():
    executor, store, risk, redis = _executor(
        RuntimeError("request timed out after submission")
    )
    result = executor.execute(
        _signal(), "okx", "BTC/USDT", 0.01, 1.0, 0.2, 50, _plan()
    )
    assert result.status == "EMERGENCY_EXIT"
    assert store.positions[result.position_id]["status"] == "EMERGENCY_EXIT"
    assert store.orders[0]["status"] == "SUBMISSION_UNKNOWN"
    assert not risk.released
    assert redis.get("core:kill_switch") == "true"


# --- recovery -------------------------------------------------------------


def _phantom_position():
    return {
        "position_id": "pos-1",
        "exchange": "okx",
        "market_type": "linear_perpetual",
        "symbol": "LINK/USDT:USDT",
        "side": "SHORT",
        "status": "EMERGENCY_EXIT",
        "quantity": 0.0,
        "reserved_risk_usdt": 0.2,
        "risk_budget_usdt": 1.0,
        "notional_usdt": 0.0,
    }


def _emergency_store():
    store = FakeStore()
    store.positions["pos-1"] = _phantom_position()
    return store


def _persisted_unknown_record(error, with_symbol=True):
    record = {
        "position_id": "pos-1",
        "exchange": "okx",
        "exchange_order_id": None,
        "client_order_id": "dir-unknown",
        "order_role": "ENTRY",
        "side": "sell",
        "order_type": "market",
        "requested_qty": 6.9,
        "filled_qty": 0.0,
        "reduce_only": False,
        "status": "SUBMISSION_UNKNOWN",
        "raw_response": {"error": error},
    }
    if with_symbol:
        record["raw_response"]["symbol"] = "LINK/USDT:USDT"
    return record


def _recovery_executor(store, halts):
    return SimpleNamespace(
        db_store=store,
        position_manager=DirectionalPositionManager(store),
        risk_manager=FakeRiskManager(),
        order_adapter=SimpleNamespace(),
        _halt=halts.append,
    )


def test_recovery_settles_persisted_definitive_rejection_and_closes_phantom():
    store = _emergency_store()
    halts = []
    outcome = resolve_unknown_entry(
        _recovery_executor(store, halts),
        _persisted_unknown_record(OKX_PERMISSION_ERROR),
    )
    assert outcome == "RESOLVED_REJECTED"
    assert store.positions["pos-1"]["status"] == "CLOSED"
    assert store.orders[0]["status"] == "rejected"
    assert halts == []


def test_recovery_settles_rejection_even_without_symbol_column():
    store = _emergency_store()
    outcome = resolve_unknown_entry(
        _recovery_executor(store, []),
        _persisted_unknown_record(OKX_PERMISSION_ERROR, with_symbol=False),
    )
    assert outcome == "RESOLVED_REJECTED"
    assert store.positions["pos-1"]["status"] == "CLOSED"


def test_recovery_keeps_ambiguous_submission_unresolved():
    store = _emergency_store()
    outcome = resolve_unknown_entry(
        _recovery_executor(store, []),
        _persisted_unknown_record("request timed out after submission"),
    )
    assert outcome == "UNRESOLVED"
    assert store.positions["pos-1"]["status"] == "EMERGENCY_EXIT"


# --- reconciliation -------------------------------------------------------


class ReconcileStore(FakeStore):
    def __init__(self, orders=None):
        super().__init__()
        self.unresolved_orders = list(orders or [])

    def load_unresolved_directional_entry_orders(self):
        return list(self.unresolved_orders)


def _reconciler(store, redis):
    return DirectionalReconciler(store, redis, exchange_provider=None)


def test_reconciliation_clears_stale_execution_halt_when_clean():
    redis = FakeRedis()
    redis.set("core:kill_switch", "true")
    redis.set(
        "core:kill_switch_reason",
        "auto:directional_execution:entry_submission_uncertain:" + OKX_PERMISSION_ERROR,
    )
    reconciler = _reconciler(ReconcileStore(), redis)
    assert reconciler.reconcile() == []
    assert redis.get("core:kill_switch") == "false"
    assert redis.get("core:kill_switch_reason") == ""


def test_reconciliation_leaves_manual_or_foreign_halts_untouched():
    redis = FakeRedis()
    redis.set("core:kill_switch", "true")
    redis.set("core:kill_switch_reason", "manual:operator")
    reconciler = _reconciler(ReconcileStore(), redis)
    assert reconciler.reconcile() == []
    assert redis.get("core:kill_switch") == "true"
    assert redis.get("core:kill_switch_reason") == "manual:operator"


class HaltRaisingStore(ReconcileStore):
    """Simulates the execution thread halting after the cycle started."""

    def __init__(self, redis, new_reason):
        super().__init__()
        self.redis = redis
        self.new_reason = new_reason

    def load_open_directional_positions(self):
        self.redis.set("core:kill_switch", "true")
        self.redis.set("core:kill_switch_reason", self.new_reason)
        return []


def test_reconciliation_does_not_clear_a_halt_raised_mid_cycle():
    redis = FakeRedis()
    redis.set("core:kill_switch", "true")
    redis.set(
        "core:kill_switch_reason",
        "auto:directional_execution:entry_submission_uncertain:old",
    )
    new_reason = "auto:directional_execution:position_state_persistence_failed"
    reconciler = _reconciler(HaltRaisingStore(redis, new_reason), redis)
    assert reconciler.reconcile() == []
    assert redis.get("core:kill_switch") == "true"
    assert redis.get("core:kill_switch_reason") == new_reason


def test_reconciliation_keeps_execution_halt_while_an_order_is_unresolved():
    store = ReconcileStore([_persisted_unknown_record("request timed out")])
    store.positions["pos-1"] = _phantom_position()
    redis = FakeRedis()
    redis.set("core:kill_switch", "true")
    redis.set(
        "core:kill_switch_reason",
        "auto:directional_execution:entry_submission_uncertain:timeout",
    )
    reconciler = _reconciler(store, redis)
    halts = []
    reconciler.resolve_unresolved_entry_callback = lambda record: resolve_unknown_entry(
        _recovery_executor(store, halts), record
    )
    issues = reconciler.reconcile()
    unresolved = [
        issue for issue in issues if issue.issue_type == "ENTRY_ORDER_UNRESOLVED"
    ]
    assert len(unresolved) == 1
    # Proves the resolver on the reconciler actually ran; a duplicate issue or
    # a silently ignored callback would fail here.
    assert "resolution outcome=UNRESOLVED" in unresolved[0].details
    assert redis.get("core:kill_switch") == "true"
    assert redis.get("core:kill_switch_reason").startswith("auto:directional_execution:")


def test_reconciliation_resolves_production_phantom_and_clears_execution_halt():
    store = ReconcileStore([_persisted_unknown_record(OKX_PERMISSION_ERROR)])
    store.positions["pos-1"] = _phantom_position()
    redis = FakeRedis()
    redis.set("core:kill_switch", "true")
    redis.set(
        "core:kill_switch_reason",
        "auto:directional_execution:entry_submission_uncertain:" + OKX_PERMISSION_ERROR,
    )
    reconciler = _reconciler(store, redis)
    reconciler.resolve_unresolved_entry_callback = lambda record: resolve_unknown_entry(
        _recovery_executor(store, []), record
    )
    assert reconciler.reconcile() == []
    assert store.positions["pos-1"]["status"] == "CLOSED"
    assert store.orders[0]["status"] == "rejected"
    assert redis.get("core:kill_switch") == "false"
    assert redis.get("core:kill_switch_reason") == ""


def test_reconciliation_stays_halted_when_the_resolver_raises():
    store = ReconcileStore([_persisted_unknown_record(OKX_PERMISSION_ERROR)])
    store.positions["pos-1"] = _phantom_position()
    redis = FakeRedis()
    redis.set("core:kill_switch", "true")
    redis.set(
        "core:kill_switch_reason",
        "auto:directional_execution:entry_submission_uncertain:" + OKX_PERMISSION_ERROR,
    )
    reconciler = _reconciler(store, redis)

    def _boom(_record):
        raise RuntimeError("exchange lookup exploded")

    reconciler.resolve_unresolved_entry_callback = _boom
    issues = reconciler.reconcile()
    unresolved = [
        issue for issue in issues if issue.issue_type == "ENTRY_ORDER_UNRESOLVED"
    ]
    assert len(unresolved) == 1
    assert "resolution outcome=RESOLVER_ERROR" in unresolved[0].details
    assert redis.get("core:kill_switch") == "true"


# --- runtime resolver factory ---------------------------------------------


def _runtime_resolver(store, redis=None, exchange=None):
    return build_unresolved_entry_resolver(
        {("okx", "linear_perpetual"): exchange or SimpleNamespace()},
        store,
        DirectionalPositionManager(store),
        FakeRiskManager(),
        redis or FakeRedis(),
    )


def test_runtime_resolver_settles_definitive_rejection_from_position_metadata():
    # Order rows have no symbol/market_type; the resolver must read them from
    # the position and must not raise a scope error while doing so.
    store = _emergency_store()
    outcome = _runtime_resolver(store)(_persisted_unknown_record(OKX_PERMISSION_ERROR))
    assert outcome == "RESOLVED_REJECTED"
    assert store.positions["pos-1"]["status"] == "CLOSED"
    assert store.orders[0]["status"] == "rejected"


def test_runtime_resolver_keeps_ambiguous_without_a_position_metadata():
    store = FakeStore()
    outcome = _runtime_resolver(store)(
        _persisted_unknown_record("request timed out after submission")
    )
    assert outcome == "UNRESOLVED"
    assert store.orders == []
