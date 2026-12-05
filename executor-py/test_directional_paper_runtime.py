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
