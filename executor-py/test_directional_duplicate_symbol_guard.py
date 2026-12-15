"""Regression tests for the live 2026-12-15 duplicate-symbol cycle.

Two XAU/USDT:USDT shorts were open at once (a4115445 and ad902478, 0.002 each).
The venue nets one position per symbol, so it reported 0.004 while each row
expected 0.002. Reconcile flagged POSITION_QUANTITY_DRIFT on both healthy
positions, set kill_switch with auto:directional_reconciliation:... and flipped
them to EMERGENCY_EXIT within a minute of entry.

Reconcile must compare the summed expectation per (exchange, symbol, side), and
entry must refuse a second position on a symbol that is still open.
"""

import pytest

from directional_order_executor import DirectionalExecutionResult, DirectionalOrderExecutor
from directional_reconcile import DirectionalReconciler, ExchangePosition
from test_directional_recovery import FakeExchangeProvider, FakeRedis, FakeStore, _position


def _position_row(position_id, quantity=0.002):
    position = _position()
    position.update({
        "position_id": position_id, "symbol": "XAU/USDT:USDT", "side": "SHORT",
        "quantity": quantity, "initial_sl": 3728.78, "current_sl": 3728.78,
        "exchange_stop_order_id": f"stop-{position_id}",
    })
    return position


class MultiPositionStore(FakeStore):
    def __init__(self, positions):
        super().__init__(positions[0])
        self.positions = [dict(item) for item in positions]


def test_two_legs_on_one_symbol_do_not_report_quarter_drift():
    store = MultiPositionStore([_position_row("pos-a"), _position_row("pos-b")])
    provider = FakeExchangeProvider([ExchangePosition("XAU/USDT:USDT", "SHORT", 0.004)])
    reconciler = DirectionalReconciler(store, FakeRedis(), provider)

    issues = reconciler.reconcile()

    # Stop-order fixtures are per-position; this test owns the quantity axis.
    assert [issue.issue_type for issue in issues if issue.issue_type == "POSITION_QUANTITY_DRIFT"] == []


def test_aggregate_drift_is_still_reported():
    store = MultiPositionStore([_position_row("pos-a"), _position_row("pos-b")])
    provider = FakeExchangeProvider([ExchangePosition("XAU/USDT:USDT", "SHORT", 0.002)])
    reconciler = DirectionalReconciler(store, FakeRedis(), provider)

    issues = reconciler.reconcile()

    drift = [issue for issue in issues if issue.issue_type == "POSITION_QUANTITY_DRIFT"]
    assert len(drift) == 1
    assert "database=0.004" in drift[0].details
    assert "exchange=0.002" in drift[0].details


class OpenPositionStore:
    def __init__(self, positions):
        self.positions = list(positions)
        self.claims = []

    def load_open_directional_positions(self):
        return list(self.positions)

    def claim_signal(self, payload):
        self.claims.append(payload)
        return True

    def record_signal_outcome(self, payload, outcome):
        return True


def _executor(store):
    executor = DirectionalOrderExecutor.__new__(DirectionalOrderExecutor)
    executor.db_store = store
    executor.halted_reason = None
    return executor


def test_second_entry_on_open_symbol_is_refused_before_any_order():
    store = OpenPositionStore([{
        "position_id": "pos-a", "exchange": "mexc", "symbol": "XAU/USDT:USDT",
        "status": "EMERGENCY_EXIT",
    }])
    executor = _executor(store)
    called = []
    executor._execute_once = lambda *args, **kwargs: called.append(args)

    result = executor.execute(
        signal=None, exchange="mexc", symbol="XAU/USDT:USDT", quantity=0.002,
        group_budget_usdt=1.0, risk_amount_usdt=0.06, notional_usdt=7.4,
        execution_plan=None,
    )

    assert isinstance(result, DirectionalExecutionResult)
    assert result.status == "DUPLICATE_POSITION"
    assert result.reason == "symbol_position_already_open"
    assert called == []


def test_entry_proceeds_when_the_symbol_is_free():
    store = OpenPositionStore([{
        "position_id": "pos-z", "exchange": "mexc", "symbol": "ENA/USDT:USDT",
        "status": "PROTECTED",
    }])
    executor = _executor(store)
    executor._execute_once = lambda *args, **kwargs: DirectionalExecutionResult(
        "pos-new", "OPENED", "filled",
    )

    result = executor.execute(
        signal=None, exchange="okx", symbol="XAU/USDT:USDT", quantity=0.002,
        group_budget_usdt=1.0, risk_amount_usdt=0.06, notional_usdt=7.4,
        execution_plan=None,
    )

    assert result.status == "OPENED"


def test_exit_pending_position_does_not_need_a_live_stop():
    # The stop is cancelled once the exit order is in flight; reconcile must
    # not flip the closing position to EMERGENCY_EXIT.
    position = _position_row("pos-exit")
    position["status"] = "EXIT_PENDING"
    store = MultiPositionStore([position])
    provider = FakeExchangeProvider(
        [ExchangePosition("XAU/USDT:USDT", "SHORT", 0.002)], stop_order=None,
    )
    reconciler = DirectionalReconciler(store, FakeRedis(), provider)

    issues = reconciler.reconcile()

    assert [issue.issue_type for issue in issues if issue.issue_type
            in ("PROTECTIVE_STOP_UNAVAILABLE", "POSITION_NOT_PROTECTED")] == []
