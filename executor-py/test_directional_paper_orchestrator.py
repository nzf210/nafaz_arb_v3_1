import pytest

from directional_execution import ExecutionPlan
from directional_lifecycle import PositionState
from directional_paper_orchestrator import PaperDirectionalOrchestrator
from directional_paper_runtime import PaperDirectionalRuntime


class Store:
    def __init__(self):
        self.position = None
        self.events = []
        self.orders = []
        self.pnl_events = []
        self.fail_stop_order = False
        self.fail_entry_order = False
        self.budget_reservations = {}

    def create_directional_position(self, position):
        if self.position is not None:
            return False
        self.position = dict(position)
        return True

    def load_open_directional_positions(self):
        if self.position is None or self.position["status"] in ("CLOSED", "CANCELLED"):
            return []
        return [self.position]

    def update_directional_position(self, position_id, updates):
        self.position.update(updates)
        return True

    def record_directional_event(self, position_id, event_type, payload):
        self.events.append((event_type, payload))
        return True

    def upsert_directional_order(self, order):
        if self.fail_entry_order and order.get("order_role") == "ENTRY":
            return False
        if self.fail_stop_order and order.get("order_role") == "STOP_LOSS":
            return False
        self.orders.append(order)
        return True

    def update_directional_order_status(self, order_id, status):
        return True

    def directional_active_budget_reservations(self):
        return {
            "reservations": dict(self.budget_reservations),
            "incomplete_position_ids": [],
        }

    def record_directional_pnl_event(self, **event):
        self.pnl_events.append(event)
        return True


class Risk:
    def __init__(self):
        self.reserved = []
        self.released = []
        self.db_store = None

    def reserve_position(self, **kwargs):
        self.reserved.append(kwargs)
        if self.db_store is not None:
            self.db_store.budget_reservations[kwargs["position_id"]] = {
                "risk_group_id": kwargs["risk_group_id"],
                "risk_amount_usdt": kwargs["risk_amount_usdt"],
                "notional_usdt": kwargs["notional_usdt"],
            }
        return True

    def release_position(self, position_id):
        self.released.append(position_id)
        if self.db_store is not None:
            self.db_store.budget_reservations.pop(position_id, None)
        return True


class Redis:
    def __init__(self):
        self.values = {}

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value):
        self.values[key] = value


def test_paper_orchestrator_opens_and_protects_spot_position(tmp_path):
    runtime = PaperDirectionalRuntime(str(tmp_path / "orchestrator.sqlite3"), {"BTC/USDT": 100})
    store, risk, redis = Store(), Risk(), Redis()
    orchestrator = PaperDirectionalOrchestrator(
        runtime, store, risk, redis, "spot",
        stop_buffer_atr=0.5, quantity_step=0.01, minimum_quantity=0.01,
        clock_ms=lambda: 1234567890000,
    )

    result = orchestrator.open_from_signal(
        {
            "position_id": "paper-signal-1",
            "risk_group_id": "paper-signal-1",
            "strategy_type": "SPOT_LONG",
            "market_type": "spot",
            "symbol": "BTC/USDT",
            "side": "LONG",
            "risk_budget_usdt": 2.0,
            "entry_price": 100.0,
            "current_sl": 90.0,
            "tp1_price": 108.0,
            "tp2_price": 115.0,
            "tp1_hit": False,
            "trailing_active": False,
            "realized_pnl_usdt": 0.0,
            "exit_fee_usdt": 0.0,
        },
        quantity=1.0,
        execution_plan=ExecutionPlan(True, "MARKET", "BUY", 1.0, None, "paper"),
        group_budget_usdt=2.0,
        risk_amount_usdt=2.0,
        notional_usdt=100.0,
        client_order_id="paper-entry-signal-1",
    )

    assert result["status"] == PositionState.PROTECTED.value
    assert result["filled_quantity"] == pytest.approx(1.0)
    assert store.position["status"] == PositionState.PROTECTED.value
    assert store.position["protection_status"] == "VERIFIED"
    assert runtime.spot_balance("BTC/USDT") == pytest.approx(1.0)
    assert store.orders[0]["order_role"] == "ENTRY"
    assert store.orders[1]["order_role"] == "STOP_LOSS"
    assert risk.reserved[0]["position_id"] == "paper-signal-1"


def test_paper_orchestrator_rejects_non_paper_market_and_live_exchange(tmp_path):
    runtime = PaperDirectionalRuntime(str(tmp_path / "guard.sqlite3"), {"BTC/USDT": 100})
    orchestrator = PaperDirectionalOrchestrator(
        runtime, Store(), Risk(), Redis(), "spot",
        stop_buffer_atr=0.5, quantity_step=0.01, minimum_quantity=0.01,
    )
    position = {
        "position_id": "not-paper",
        "risk_group_id": "not-paper",
        "strategy_type": "SPOT_LONG",
        "exchange": "binance",
        "market_type": "spot",
        "symbol": "BTC/USDT",
        "side": "LONG",
        "risk_budget_usdt": 2.0,
        "current_sl": 90.0,
    }
    with pytest.raises(ValueError, match="non-paper"):
        orchestrator.open_from_signal(
            position, quantity=1.0,
            execution_plan=ExecutionPlan(True, "MARKET", "BUY", 1.0, None, "paper"),
            group_budget_usdt=2.0, risk_amount_usdt=2.0,
            notional_usdt=100.0, client_order_id="live-refused",
        )



def test_orchestrator_cancels_unrecorded_stop_and_emergency_closes_filled_entry(tmp_path):
    runtime = PaperDirectionalRuntime(str(tmp_path / "stop-persist-failure.sqlite3"), {"BTC/USDT": 100.0})
    store, risk, redis = Store(), Risk(), Redis()
    store.fail_stop_order = True
    orchestrator = PaperDirectionalOrchestrator(
        runtime, store, risk, redis, "spot",
        stop_buffer_atr=0.5, quantity_step=0.01, minimum_quantity=0.01,
    )

    result = orchestrator.open_from_signal(
        {
            "position_id": "paper-stop-persist-failure",
            "risk_group_id": "paper-stop-persist-failure",
            "strategy_type": "SPOT_LONG",
            "market_type": "spot",
            "symbol": "BTC/USDT",
            "side": "LONG",
            "risk_budget_usdt": 2.0,
            "entry_price": 100.0,
            "current_sl": 90.0,
            "tp1_price": 108.0,
            "tp2_price": 115.0,
            "tp1_hit": False,
            "trailing_active": False,
            "realized_pnl_usdt": 0.0,
            "exit_fee_usdt": 0.0,
        },
        quantity=1.0,
        execution_plan=ExecutionPlan(True, "MARKET", "BUY", 1.0, None, "paper"),
        group_budget_usdt=2.0,
        risk_amount_usdt=2.0,
        notional_usdt=100.0,
        client_order_id="paper-stop-persist-failure-entry",
    )

    assert result["status"] == PositionState.CLOSED.value
    assert result["emergency_exit"].status == "CLOSED"
    assert runtime.spot_balance("BTC/USDT") == pytest.approx(0.0)
    assert runtime.reconcile()["ready"] is True
    assert risk.released == ["paper-stop-persist-failure"]


def test_orchestrator_reconciles_ohlc_stop_fill_to_closed_position(tmp_path):
    runtime = PaperDirectionalRuntime(str(tmp_path / "ohlc-stop.sqlite3"), {"BTC/USDT": 100.0})
    store, risk, redis = Store(), Risk(), Redis()
    orchestrator = PaperDirectionalOrchestrator(
        runtime, store, risk, redis, "spot",
        stop_buffer_atr=0.5, quantity_step=0.01, minimum_quantity=0.01,
        clock_ms=lambda: 1234567890000,
    )
    result = orchestrator.open_from_signal(
        {
            "position_id": "paper-ohlc-stop",
            "risk_group_id": "paper-ohlc-stop",
            "strategy_type": "SPOT_LONG",
            "market_type": "spot",
            "symbol": "BTC/USDT",
            "side": "LONG",
            "risk_budget_usdt": 2.0,
            "entry_price": 100.0,
            "current_sl": 90.0,
            "tp1_price": 108.0,
            "tp2_price": 115.0,
            "tp1_hit": False,
            "trailing_active": False,
            "realized_pnl_usdt": 0.0,
            "exit_fee_usdt": 0.0,
        },
        quantity=0.5,
        execution_plan=ExecutionPlan(True, "MARKET", "BUY", 0.5, None, "paper"),
        group_budget_usdt=2.0,
        risk_amount_usdt=2.0,
        notional_usdt=50.0,
        client_order_id="paper-ohlc-stop-entry",
    )
    assert result["status"] == PositionState.PROTECTED.value
    stop_id = store.position["exchange_stop_order_id"]

    exits = orchestrator.process_bar("BTC/USDT", 100.0, 101.0, 89.0, 92.0)

    assert len(exits) == 1
    assert exits[0]["status"] == PositionState.CLOSED.value
    assert exits[0]["reason"] == "paper_protective_stop_filled"
    assert store.position["status"] == PositionState.CLOSED.value
    assert store.position["exchange_stop_order_id"] is None
    assert store.position["pnl_status"] == "INCOMPLETE"
    assert runtime.spot_balance("BTC/USDT") == pytest.approx(0.0)
    assert runtime.fetch_stop(stop_id, "BTC/USDT").status == "closed"
    assert runtime.reconcile()["ready"] is True
    assert risk.released == ["paper-ohlc-stop"]



def test_recovery_restores_broker_and_validates_protected_position(tmp_path):
    database = str(tmp_path / "restart.sqlite3")
    runtime = PaperDirectionalRuntime(database, {"BTC/USDT": 100.0})
    store, risk, redis = Store(), Risk(), Redis()
    first = PaperDirectionalOrchestrator(
        runtime, store, risk, redis, "spot",
        stop_buffer_atr=0.5, quantity_step=0.01, minimum_quantity=0.01,
        clock_ms=lambda: 1234567890000,
    )
    result = first.open_from_signal(
        {
            "position_id": "restart-position",
            "risk_group_id": "restart-position",
            "strategy_type": "SPOT_LONG",
            "market_type": "spot",
            "symbol": "BTC/USDT",
            "side": "LONG",
            "risk_budget_usdt": 2.0,
            "entry_price": 100.0,
            "current_sl": 90.0,
            "tp1_price": 108.0,
            "tp2_price": 115.0,
            "tp1_hit": False,
            "trailing_active": False,
            "realized_pnl_usdt": 0.0,
            "exit_fee_usdt": 0.0,
        },
        quantity=0.5,
        execution_plan=ExecutionPlan(True, "MARKET", "BUY", 0.5, None, "paper"),
        group_budget_usdt=2.0,
        risk_amount_usdt=2.0,
        notional_usdt=50.0,
        client_order_id="restart-entry",
    )
    assert result["status"] == PositionState.PROTECTED.value

    restarted_runtime = PaperDirectionalRuntime(database)
    restarted = PaperDirectionalOrchestrator(
        restarted_runtime, store, risk, redis, "spot",
        stop_buffer_atr=0.5, quantity_step=0.01, minimum_quantity=0.01,
    )
    report = restarted.recover()

    assert report["ready"] is True, report
    assert report["action"] == "RESUME"
    assert report["open_positions_checked"] == 1
    assert restarted_runtime.spot_balance("BTC/USDT") == pytest.approx(0.5)


def test_recovery_fails_closed_when_protective_stop_is_missing(tmp_path):
    database = str(tmp_path / "restart-missing-stop.sqlite3")
    runtime = PaperDirectionalRuntime(database, {"BTC/USDT": 100.0})
    store, risk, redis = Store(), Risk(), Redis()
    first = PaperDirectionalOrchestrator(
        runtime, store, risk, redis, "spot",
        stop_buffer_atr=0.5, quantity_step=0.01, minimum_quantity=0.01,
        clock_ms=lambda: 1234567890000,
    )
    first.open_from_signal(
        {
            "position_id": "restart-unprotected",
            "risk_group_id": "restart-unprotected",
            "strategy_type": "SPOT_LONG",
            "market_type": "spot",
            "symbol": "BTC/USDT",
            "side": "LONG",
            "risk_budget_usdt": 2.0,
            "entry_price": 100.0,
            "current_sl": 90.0,
            "tp1_price": 108.0,
            "tp2_price": 115.0,
            "tp1_hit": False,
            "trailing_active": False,
            "realized_pnl_usdt": 0.0,
            "exit_fee_usdt": 0.0,
        },
        quantity=0.5,
        execution_plan=ExecutionPlan(True, "MARKET", "BUY", 0.5, None, "paper"),
        group_budget_usdt=2.0,
        risk_amount_usdt=2.0,
        notional_usdt=50.0,
        client_order_id="restart-unprotected-entry",
    )
    store.position["exchange_stop_order_id"] = "missing-stop"

    restarted = PaperDirectionalOrchestrator(
        PaperDirectionalRuntime(database), store, risk, redis, "spot",
        stop_buffer_atr=0.5, quantity_step=0.01, minimum_quantity=0.01,
    )
    report = restarted.recover()

    assert report["ready"] is False
    assert report["action"] == "HALT_FOR_MANUAL_RECONCILIATION"
    assert any(item["type"] == "POSITION_RECOVERY_MISMATCH" for item in report["issues"])
    assert redis.get("core:kill_switch") is not None



def _open_recovery_fixture(tmp_path, position_id="fault-injection-position"):
    runtime = PaperDirectionalRuntime(
        str(tmp_path / f"{position_id}.sqlite3"), {"BTC/USDT": 100.0}
    )
    store, risk, redis = Store(), Risk(), Redis()
    orchestrator = PaperDirectionalOrchestrator(
        runtime, store, risk, redis, "spot",
        stop_buffer_atr=0.5, quantity_step=0.01, minimum_quantity=0.01,
        clock_ms=lambda: 1234567890000,
    )
    result = orchestrator.open_from_signal(
        {
            "position_id": position_id,
            "risk_group_id": position_id,
            "strategy_type": "SPOT_LONG",
            "market_type": "spot",
            "symbol": "BTC/USDT",
            "side": "LONG",
            "risk_budget_usdt": 2.0,
            "entry_price": 100.0,
            "current_sl": 90.0,
            "tp1_price": 108.0,
            "tp2_price": 115.0,
            "tp1_hit": False,
            "trailing_active": False,
            "realized_pnl_usdt": 0.0,
            "exit_fee_usdt": 0.0,
        },
        quantity=0.5,
        execution_plan=ExecutionPlan(True, "MARKET", "BUY", 0.5, None, "paper"),
        group_budget_usdt=2.0,
        risk_amount_usdt=2.0,
        notional_usdt=50.0,
        client_order_id=f"{position_id}-entry",
    )
    return runtime, store, risk, redis, orchestrator, result


def test_fault_injection_entry_fill_before_protection_state_persisted_halts_on_restart(tmp_path):
    runtime2 = PaperDirectionalRuntime(
        str(tmp_path / "entry-crash.sqlite3"), {"BTC/USDT": 100.0}
    )
    store2, risk2, redis2 = Store(), Risk(), Redis()
    first2 = PaperDirectionalOrchestrator(
        runtime2, store2, risk2, redis2, "spot",
        stop_buffer_atr=0.5, quantity_step=0.01, minimum_quantity=0.01,
    )
    position = {
        "position_id": "entry-fill-crash",
        "risk_group_id": "entry-fill-crash",
        "strategy_type": "SPOT_LONG",
        "market_type": "spot",
        "symbol": "BTC/USDT",
        "side": "LONG",
        "risk_budget_usdt": 2.0,
        "entry_price": 100.0,
        "current_sl": 90.0,
        "tp1_price": 108.0,
        "tp2_price": 115.0,
        "tp1_hit": False,
        "trailing_active": False,
        "realized_pnl_usdt": 0.0,
        "exit_fee_usdt": 0.0,
    }
    submit = runtime2.submit_entry

    def crash_after_fill(*args, **kwargs):
        submit(*args, **kwargs)
        raise RuntimeError("simulated crash after durable broker fill")

    runtime2.submit_entry = crash_after_fill
    with pytest.raises(RuntimeError, match="simulated crash"):
        first2.open_from_signal(
            position, quantity=0.5,
            execution_plan=ExecutionPlan(True, "MARKET", "BUY", 0.5, None, "paper"),
            group_budget_usdt=2.0, risk_amount_usdt=2.0,
            notional_usdt=50.0, client_order_id="entry-fill-crash-order",
        )

    restarted = PaperDirectionalOrchestrator(
        PaperDirectionalRuntime(str(tmp_path / "entry-crash.sqlite3")),
        store2, risk2, redis2, "spot",
        stop_buffer_atr=0.5, quantity_step=0.01, minimum_quantity=0.01,
    )
    report = restarted.recover()
    assert report["ready"] is False
    assert report["action"] == "HALT_FOR_MANUAL_RECONCILIATION"
    assert any(
        "not in a verified protected state" in item["reason"]
        for item in report["issues"]
    )


def test_fault_injection_entry_fill_but_order_record_missing_emergency_closes(tmp_path):
    runtime = PaperDirectionalRuntime(
        str(tmp_path / "entry-order-record-failure.sqlite3"), {"BTC/USDT": 100.0}
    )
    store, risk, redis = Store(), Risk(), Redis()
    store.fail_entry_order = True
    orchestrator = PaperDirectionalOrchestrator(
        runtime, store, risk, redis, "spot",
        stop_buffer_atr=0.5, quantity_step=0.01, minimum_quantity=0.01,
    )
    result = orchestrator.open_from_signal(
        {
            "position_id": "entry-order-record-failure",
            "risk_group_id": "entry-order-record-failure",
            "strategy_type": "SPOT_LONG",
            "market_type": "spot",
            "symbol": "BTC/USDT",
            "side": "LONG",
            "risk_budget_usdt": 2.0,
            "entry_price": 100.0,
            "current_sl": 90.0,
            "tp1_price": 108.0,
            "tp2_price": 115.0,
            "tp1_hit": False,
            "trailing_active": False,
            "realized_pnl_usdt": 0.0,
            "exit_fee_usdt": 0.0,
        },
        quantity=0.5,
        execution_plan=ExecutionPlan(True, "MARKET", "BUY", 0.5, None, "paper"),
        group_budget_usdt=2.0,
        risk_amount_usdt=2.0,
        notional_usdt=50.0,
        client_order_id="entry-order-record-failure-client",
    )
    assert result["status"] == PositionState.CLOSED.value
    assert result["emergency_exit"].status == "CLOSED"
    assert runtime.spot_balance("BTC/USDT") == pytest.approx(0.0)
    assert risk.released == ["entry-order-record-failure"]


def test_fault_injection_stop_placed_but_position_not_marked_protected_halts(tmp_path):
    runtime, store, risk, redis, first, result = _open_recovery_fixture(
        tmp_path, "stop-status-crash"
    )
    assert result["status"] == PositionState.PROTECTED.value
    store.position["status"] = PositionState.PROTECTION_PENDING.value
    store.position["protection_status"] = "PENDING"
    store.position["exchange_stop_order_id"] = None

    restarted = PaperDirectionalOrchestrator(
        PaperDirectionalRuntime(str(tmp_path / "stop-status-crash.sqlite3")),
        store, risk, redis, "spot",
        stop_buffer_atr=0.5, quantity_step=0.01, minimum_quantity=0.01,
    )
    report = restarted.recover()
    assert report["ready"] is False
    assert report["action"] == "HALT_FOR_MANUAL_RECONCILIATION"
    assert any(
        "not in a verified protected state" in item["reason"]
        for item in report["issues"]
    )


def test_fault_injection_failed_emergency_exit_never_resumes_unprotected_after_restart(tmp_path):
    runtime, store, risk, redis, first, result = _open_recovery_fixture(
        tmp_path, "emergency-exit-restart"
    )
    assert result["status"] == PositionState.PROTECTED.value
    stop_id = store.position["exchange_stop_order_id"]
    assert runtime.cancel_stop("spot", stop_id, "BTC/USDT") is True
    store.position["status"] = PositionState.EMERGENCY_EXIT.value
    store.position["protection_status"] = "FAILED"
    store.position["exchange_stop_order_id"] = None

    restarted = PaperDirectionalOrchestrator(
        PaperDirectionalRuntime(str(tmp_path / "emergency-exit-restart.sqlite3")),
        store, risk, redis, "spot",
        stop_buffer_atr=0.5, quantity_step=0.01, minimum_quantity=0.01,
    )
    report = restarted.recover()
    assert report["ready"] is False
    assert report["action"] == "HALT_FOR_MANUAL_RECONCILIATION"
    assert any(
        "not in a verified protected state" in item["reason"]
        for item in report["issues"]
    )
    assert restarted.runtime.spot_balance("BTC/USDT") == pytest.approx(0.5)



def test_fault_injection_orphaned_risk_reservation_halts_after_restart(tmp_path):
    runtime = PaperDirectionalRuntime(
        str(tmp_path / "orphan-risk.sqlite3"), {"BTC/USDT": 100.0}
    )
    store, risk, redis = Store(), Risk(), Redis()
    store.budget_reservations["orphan-position"] = {
        "risk_group_id": "orphan-position",
        "risk_amount_usdt": 2.0,
        "notional_usdt": 50.0,
    }
    restarted = PaperDirectionalOrchestrator(
        PaperDirectionalRuntime(str(tmp_path / "orphan-risk.sqlite3")),
        store, risk, redis, "spot",
        stop_buffer_atr=0.5, quantity_step=0.01, minimum_quantity=0.01,
    )
    report = restarted.recover()
    assert report["ready"] is False
    assert report["action"] == "HALT_FOR_MANUAL_RECONCILIATION"
    assert any(
        item["type"] == "ORPHAN_RISK_RESERVATION"
        and item["position_id"] == "orphan-position"
        for item in report["issues"]
    )
