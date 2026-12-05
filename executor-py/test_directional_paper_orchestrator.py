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
        if self.fail_stop_order and order.get("order_role") == "STOP_LOSS":
            return False
        self.orders.append(order)
        return True

    def update_directional_order_status(self, order_id, status):
        return True

    def record_directional_pnl_event(self, **event):
        self.pnl_events.append(event)
        return True


class Risk:
    def __init__(self):
        self.reserved = []
        self.released = []

    def reserve_position(self, **kwargs):
        self.reserved.append(kwargs)
        return True

    def release_position(self, position_id):
        self.released.append(position_id)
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
