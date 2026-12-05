import pytest

from directional_execution import ExecutionPlan
from directional_paper_runtime import PaperDirectionalRuntime


def _plan(side="BUY"):
    return ExecutionPlan(True, "MARKET", side, 1.0, None, "paper_runtime_test")


def test_paper_runtime_restores_entry_stop_and_spot_inventory_after_restart(tmp_path):
    database = str(tmp_path / "paper.sqlite3")
    runtime = PaperDirectionalRuntime(
        database, {"BTC/USDT": 100},
        initial_spot_balances={"BTC/USDT": 2.0},
    )
    baseline = runtime.capture_spot_baseline("BTC/USDT")
    entry = runtime.submit_entry(
        "spot", "BTC/USDT", "buy", 0.25, _plan(), "durable-entry-1"
    )
    stop = runtime.place_protective_stop(
        "spot", "BTC/USDT", "sell", 0.25, 90, "durable-stop-1"
    )
    assert runtime.capture_spot_baseline("BTC/USDT") == pytest.approx(baseline)
    assert runtime.reconcile()["ready"] is True

    restarted = PaperDirectionalRuntime(database)
    assert restarted.reconcile()["ready"] is True
    duplicate = restarted.submit_entry(
        "spot", "BTC/USDT", "buy", 0.25, _plan(), "durable-entry-1"
    )
    assert duplicate.order_id == entry.order_id
    assert restarted.broker.spot_balance("BTC/USDT") == pytest.approx(2.25)
    assert restarted.fetch_stop(stop.order_id, "BTC/USDT").status == "open"

    triggered = restarted.process_bar("BTC/USDT", 95, 96, 89, 91)
    assert [item.order_id for item in triggered] == [stop.order_id]

    after_stop_restart = PaperDirectionalRuntime(database)
    assert after_stop_restart.spot_balance("BTC/USDT") == pytest.approx(baseline)
    assert after_stop_restart.fetch_stop(stop.order_id, "BTC/USDT").status == "closed"
    assert after_stop_restart.reconcile()["ready"] is True


def test_paper_runtime_recovers_futures_short_and_persists_stop_execution(tmp_path):
    database = str(tmp_path / "futures-paper.sqlite3")
    runtime = PaperDirectionalRuntime(database, {"BTC/USDT:USDT": 100})
    entry = runtime.submit_entry(
        "linear_perpetual", "BTC/USDT:USDT", "sell",
        0.4, _plan("SELL"), "futures-entry-1",
    )
    stop = runtime.place_protective_stop(
        "linear_perpetual", "BTC/USDT:USDT", "buy",
        0.4, 110, "futures-stop-1",
    )

    restarted = PaperDirectionalRuntime(database)
    assert restarted.short_quantity("BTC/USDT:USDT") == pytest.approx(0.4)
    assert restarted.reconcile()["ready"] is True
    triggered = restarted.process_bar(
        "BTC/USDT:USDT", 111, 112, 105, 108
    )
    assert [item.order_id for item in triggered] == [stop.order_id]
    assert restarted.broker.short_quantity("BTC/USDT:USDT") == 0

    final_runtime = PaperDirectionalRuntime(database)
    assert final_runtime.short_quantity("BTC/USDT:USDT") == 0
    assert final_runtime.fetch_stop(stop.order_id, "BTC/USDT:USDT").status == "closed"
    assert final_runtime.reconcile()["ready"] is True
    assert any(
        event["event_type"] == "BAR_PROCESSED"
        and event["payload"]["triggered_stop_ids"] == [stop.order_id]
        for event in final_runtime.ledger.events()
    )


def test_paper_runtime_fails_closed_when_persisted_stop_exceeds_exposure(tmp_path):
    database = str(tmp_path / "invalid-paper.sqlite3")
    runtime = PaperDirectionalRuntime(database, {"BTC/USDT": 100})
    runtime.capture_spot_baseline("BTC/USDT")
    runtime.submit_entry(
        "spot", "BTC/USDT", "buy", 0.1, _plan(), "entry-small"
    )
    runtime.place_protective_stop(
        "spot", "BTC/USDT", "sell", 0.1, 90, "stop-small"
    )

    runtime.broker._spot_balances["BTC/USDT"] = 0.05
    runtime._persist("CORRUPTED_STATE_INJECTED_FOR_TEST", {"test": True})
    report = runtime.recover()
    assert report["ready"] is False
    assert report["issues"][0]["type"] == "STOP_EXCEEDS_EXPOSURE"
    with pytest.raises(RuntimeError, match="halted"):
        runtime.submit_entry(
            "spot", "BTC/USDT", "buy", 0.01, _plan(), "must-not-enter"
        )


def test_paper_runtime_halts_and_restores_last_commit_after_ledger_failure(tmp_path, monkeypatch):
    database = str(tmp_path / "paper-write-failure.sqlite3")
    runtime = PaperDirectionalRuntime(database, {"BTC/USDT": 100})
    runtime.capture_spot_baseline("BTC/USDT")
    committed_balance = runtime.spot_balance("BTC/USDT")
    original_save = runtime.ledger.save

    def fail_save(*_args, **_kwargs):
        raise OSError("simulated disk write failure")

    monkeypatch.setattr(runtime.ledger, "save", fail_save)
    with pytest.raises(OSError, match="disk write failure"):
        runtime.submit_entry(
            "spot", "BTC/USDT", "buy", 0.1, _plan(), "not-committed"
        )
    with pytest.raises(RuntimeError, match="halted"):
        runtime.process_bar("BTC/USDT", 100, 101, 99, 100)

    monkeypatch.setattr(runtime.ledger, "save", original_save)
    report = runtime.recover()
    assert report["ready"] is True
    assert runtime.spot_balance("BTC/USDT") == pytest.approx(committed_balance)
    assert runtime.ledger.events()[-1]["event_type"] == "RUNTIME_RECOVERED"


def test_paper_runtime_partial_exit_and_final_close_are_durable(tmp_path):
    database = str(tmp_path / "paper-exits.sqlite3")
    runtime = PaperDirectionalRuntime(database, {"BTC/USDT": 100})
    runtime.capture_spot_baseline("BTC/USDT")
    runtime.submit_entry(
        "spot", "BTC/USDT", "buy", 1.0, _plan(), "exit-entry"
    )

    partial = runtime.reduce_position("spot", "BTC/USDT", "LONG", 0.4, 0.0)
    assert partial.filled_quantity == pytest.approx(0.4)
    assert runtime.spot_balance("BTC/USDT") == pytest.approx(0.6)

    restarted = PaperDirectionalRuntime(database)
    remaining_order, flat = restarted.close_position(
        "spot", "BTC/USDT", "LONG", 0.6, 0.0
    )
    assert remaining_order["filled"] == pytest.approx(0.6)
    assert flat is True

    final_runtime = PaperDirectionalRuntime(database)
    assert final_runtime.spot_balance("BTC/USDT") == pytest.approx(0.0)
    event_types = [event["event_type"] for event in final_runtime.ledger.events()]
    assert "POSITION_REDUCED" in event_types
    assert "POSITION_CLOSED" in event_types


def test_paper_runtime_rejects_non_positive_close_quantity_without_mutation(tmp_path):
    runtime = PaperDirectionalRuntime(
        str(tmp_path / "paper-close-guard.sqlite3"), {"BTC/USDT": 100}
    )
    runtime.capture_spot_baseline("BTC/USDT")
    runtime.submit_entry(
        "spot", "BTC/USDT", "buy", 0.2, _plan(), "close-guard-entry"
    )
    with pytest.raises(ValueError, match="close quantity"):
        runtime.close_position("spot", "BTC/USDT", "LONG", -0.1, 0.0)
    assert runtime.spot_balance("BTC/USDT") == pytest.approx(0.2)


def test_paper_runtime_stop_execution_is_a_durable_order_record(tmp_path):
    database = str(tmp_path / "paper-stop-order.sqlite3")
    runtime = PaperDirectionalRuntime(database, {"BTC/USDT": 100})
    runtime.capture_spot_baseline("BTC/USDT")
    runtime.submit_entry(
        "spot", "BTC/USDT", "buy", 0.3, _plan(), "stop-order-entry"
    )
    stop = runtime.place_protective_stop(
        "spot", "BTC/USDT", "sell", 0.3, 90, "stop-order-stop"
    )
    runtime.process_bar("BTC/USDT", 89, 91, 88, 90)

    restarted = PaperDirectionalRuntime(database)
    fill = restarted.fetch_order(stop.order_id, "BTC/USDT")
    assert fill.order_type == "stop_market"
    assert fill.filled_quantity == pytest.approx(0.3)
    assert fill.status == "closed"


def test_paper_runtime_cancel_open_limit_entry_is_durable(tmp_path):
    database = str(tmp_path / "paper-cancel-entry.sqlite3")
    runtime = PaperDirectionalRuntime(database, {"BTC/USDT": 100})
    limit_plan = ExecutionPlan(True, "LIMIT", "BUY", 1.0, 95.0, "below market")
    order = runtime.submit_entry(
        "spot", "BTC/USDT", "buy", 0.2, limit_plan, "cancel-entry"
    )
    assert order.status == "open"
    canceled = runtime.cancel_entry("spot", order.order_id, "BTC/USDT")
    assert canceled.status == "canceled"

    restarted = PaperDirectionalRuntime(database)
    assert restarted.fetch_order(order.order_id, "BTC/USDT").status == "canceled"


def test_production_exit_manager_runs_tp1_against_isolated_paper_adapters(tmp_path):
    from directional_exit_manager import DirectionalExitManager
    from directional_lifecycle import PositionState
    from directional_position_manager import DirectionalPositionManager
    from directional_regime import MarketRegime

    class Store:
        def __init__(self, position):
            self.position = dict(position)
            self.events = []
            self.orders = []
            self.pnl_events = []

        def load_open_directional_positions(self):
            if self.position["status"] in ("CLOSED", "CANCELLED"):
                return []
            return [self.position]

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

    class Risk:
        def __init__(self):
            self.released = []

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

    database = str(tmp_path / "paper-exit-manager.sqlite3")
    runtime = PaperDirectionalRuntime(database, {"BTC/USDT": 100})
    runtime.capture_spot_baseline("BTC/USDT")
    runtime.submit_entry(
        "spot", "BTC/USDT", "buy", 1.0, _plan(), "exit-manager-entry"
    )
    initial_stop = runtime.place_protective_stop(
        "spot", "BTC/USDT", "sell", 1.0, 90, "exit-manager-stop-1"
    )
    store = Store({
        "position_id": "paper-position-1", "risk_group_id": "paper-position-1",
        "strategy_type": "SPOT_LONG", "exchange": "paper",
        "market_type": "spot", "symbol": "BTC/USDT", "side": "LONG",
        "status": PositionState.PROTECTED.value, "quantity": 1.0,
        "risk_budget_usdt": 2.0, "entry_price": 100.0,
        "pre_entry_base_balance": 0.0, "current_sl": 90.0,
        "tp1_price": 108.0, "tp2_price": 115.0,
        "tp1_hit": False, "trailing_active": False,
        "exchange_stop_order_id": initial_stop.order_id,
        "protection_status": "VERIFIED", "realized_pnl_usdt": 0.0,
        "exit_fee_usdt": 0.0,
    })
    redis = Redis()
    position_manager = DirectionalPositionManager(store)
    manager = DirectionalExitManager(
        store, position_manager, Risk(),
        runtime.order_adapter("spot"), runtime.protection_adapter("spot"),
        redis, stop_buffer_atr=0.5, quantity_step=0.01,
        minimum_quantity=0.01, tp1_fraction=0.5,
        clock_ms=lambda: 1234567890000,
    )

    runtime.update_mark_price("BTC/USDT", 109.0)
    result = manager.process_update(
        "paper-position-1", 109.0, MarketRegime.BULLISH_STRONG,
        2.0, 100.0, 110.0,
    )

    assert result.status == PositionState.PARTIAL_EXIT.value
    assert result.quantity == pytest.approx(0.5)
    assert store.position["quantity"] == pytest.approx(0.5)
    assert store.position["tp1_hit"] is True
    assert store.position["trailing_active"] is True
    assert store.position["exchange_stop_order_id"] != initial_stop.order_id
    assert runtime.spot_balance("BTC/USDT") == pytest.approx(0.5)
    assert runtime.fetch_stop(initial_stop.order_id, "BTC/USDT").status == "canceled"
    replacement = runtime.fetch_stop(
        store.position["exchange_stop_order_id"], "BTC/USDT"
    )
    assert replacement.status == "open"
    assert replacement.quantity == pytest.approx(0.5)
    assert len(store.pnl_events) == 1
    assert store.position["pnl_status"] == "INCOMPLETE"

    runtime.update_mark_price("BTC/USDT", 116.0)
    final_exit = manager.process_update(
        "paper-position-1", 116.0, MarketRegime.BULLISH_STRONG,
        2.0, 104.0, 118.0,
    )
    assert final_exit.status == PositionState.CLOSED.value
    assert store.position["status"] == PositionState.CLOSED.value
    assert store.position["quantity"] == pytest.approx(0.0)
    assert store.position["exchange_stop_order_id"] is None
    assert runtime.spot_balance("BTC/USDT") == pytest.approx(0.0)
    assert manager.risk_manager.released == ["paper-position-1"]
