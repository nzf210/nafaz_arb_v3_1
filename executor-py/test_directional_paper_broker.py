import pytest

from directional_execution import ExecutionPlan
from directional_paper_broker import (
    PaperDirectionalBroker, PaperDirectionalOrderAdapter,
    PaperDirectionalProtectionAdapter,
)


def _market_plan(side="BUY"):
    return ExecutionPlan(True, "MARKET", side, 1.0, None, "paper_market")


def test_paper_spot_entry_and_protective_stop_preserve_preexisting_inventory():
    broker = PaperDirectionalBroker(
        {"BTC/USDT": 100}, initial_spot_balances={"BTC/USDT": 1.0},
        slippage_pct=0.1,
    )
    orders = PaperDirectionalOrderAdapter(broker, "spot")
    protection = PaperDirectionalProtectionAdapter(broker, "spot")

    baseline = orders.fetch_spot_base_balance("BTC/USDT")
    entry = orders.place_entry("BTC/USDT", "buy", 0.1, _market_plan(), "entry-1")
    assert entry.status == "closed"
    assert entry.filled_quantity == pytest.approx(0.1)
    assert broker.spot_balance("BTC/USDT") == pytest.approx(1.1)

    stop = protection.place_stop_market("BTC/USDT", "sell", 0.1, 90, True, "stop-1")
    assert protection.fetch_stop_order(stop.order_id, "BTC/USDT").status == "open"

    triggered = broker.process_bar("BTC/USDT", 95, 96, 89, 91)
    assert len(triggered) == 1
    assert triggered[0].status == "closed"
    assert broker.spot_balance("BTC/USDT") == pytest.approx(baseline)
    assert protection.fetch_stop_order(stop.order_id, "BTC/USDT").filled_quantity == pytest.approx(0.1)


def test_paper_futures_short_stop_is_reduce_only_and_closes_simulated_exposure():
    broker = PaperDirectionalBroker({"BTC/USDT:USDT": 100})
    orders = PaperDirectionalOrderAdapter(broker, "linear_perpetual")
    protection = PaperDirectionalProtectionAdapter(broker, "linear_perpetual")

    entry = orders.place_entry(
        "BTC/USDT:USDT", "sell", 0.2, _market_plan("SELL"), "entry-2"
    )
    assert entry.filled_quantity == pytest.approx(0.2)
    assert broker.short_quantity("BTC/USDT:USDT") == pytest.approx(0.2)

    stop = protection.place_stop_market(
        "BTC/USDT:USDT", "buy", 0.2, 110, True, "stop-2"
    )
    broker.process_bar("BTC/USDT:USDT", 111, 112, 105, 108)
    closed = protection.fetch_stop_order(stop.order_id, "BTC/USDT:USDT")
    assert closed.status == "closed"
    assert closed.reduce_only is True
    assert broker.short_quantity("BTC/USDT:USDT") == 0


def test_paper_spot_reduce_cannot_sell_preexisting_inventory():
    broker = PaperDirectionalBroker(
        {"BTC/USDT": 100}, initial_spot_balances={"BTC/USDT": 1.0}
    )
    orders = PaperDirectionalOrderAdapter(broker, "spot")
    with pytest.raises(RuntimeError, match="insufficient"):
        orders.reduce_position("BTC/USDT", "LONG", 0.1, baseline_base_balance=1.0)


def test_paper_partial_fill_and_cancelled_limit_are_deterministic():
    broker = PaperDirectionalBroker(
        {"BTC/USDT": 100},
        fill_model=lambda _symbol, _side, _quantity, _price: 0.5,
    )
    orders = PaperDirectionalOrderAdapter(broker, "spot")
    partial = orders.place_entry(
        "BTC/USDT", "buy", 0.1, _market_plan(), "partial-1"
    )
    assert partial.status == "canceled"
    assert partial.filled_quantity == pytest.approx(0.05)
    assert orders.fetch_order(partial.order_id, "BTC/USDT", 0.1).filled_quantity == pytest.approx(0.05)

    pending = orders.place_entry(
        "BTC/USDT", "buy", 0.1,
        ExecutionPlan(True, "LIMIT", "BUY", 0.1, 99, "passive_limit"),
        "limit-1",
    )
    assert pending.status == "open"
    cancelled = orders.cancel_entry(pending.order_id, "BTC/USDT")
    assert cancelled.status == "canceled"
    assert orders.fetch_order(pending.order_id, "BTC/USDT").filled_quantity == 0


def test_paper_entry_is_idempotent_by_client_order_id_and_has_no_exchange_client():
    broker = PaperDirectionalBroker({"BTC/USDT": 100})
    orders = PaperDirectionalOrderAdapter(broker, "spot")
    first = orders.place_entry("BTC/USDT", "buy", 0.1, _market_plan(), "same-id")
    second = orders.place_entry("BTC/USDT", "buy", 0.1, _market_plan(), "same-id")

    assert first.order_id == second.order_id
    assert broker.spot_balance("BTC/USDT") == pytest.approx(0.1)
    assert not hasattr(broker, "create_order")
    assert not hasattr(orders, "exchange")


def test_paper_protection_rejects_exposure_overrun_and_non_reduce_only():
    broker = PaperDirectionalBroker({"BTC/USDT": 100})
    orders = PaperDirectionalOrderAdapter(broker, "spot")
    protection = PaperDirectionalProtectionAdapter(broker, "spot")
    orders.fetch_spot_base_balance("BTC/USDT")
    orders.place_entry("BTC/USDT", "buy", 0.1, _market_plan(), "entry-3")

    with pytest.raises(ValueError, match="reduce-only"):
        protection.place_stop_market("BTC/USDT", "sell", 0.1, 90, False, "stop-3")
    with pytest.raises(ValueError, match="exceed remaining simulated exposure"):
        protection.place_stop_market("BTC/USDT", "sell", 0.2, 90, True, "stop-4")


def test_paper_protection_stop_can_be_cancelled_and_cannot_trigger_afterward():
    broker = PaperDirectionalBroker({"BTC/USDT": 100})
    orders = PaperDirectionalOrderAdapter(broker, "spot")
    protection = PaperDirectionalProtectionAdapter(broker, "spot")
    orders.fetch_spot_base_balance("BTC/USDT")
    orders.place_entry("BTC/USDT", "buy", 0.1, _market_plan(), "entry-cancel")
    stop = protection.place_stop_market("BTC/USDT", "sell", 0.1, 90, True, "stop-cancel")

    assert protection.cancel_stop_order(stop.order_id, "BTC/USDT") is True
    assert protection.fetch_stop_order(stop.order_id, "BTC/USDT").status == "canceled"
    assert broker.process_bar("BTC/USDT", 95, 96, 89, 91) == ()
    assert broker.spot_balance("BTC/USDT") == pytest.approx(0.1)


def test_paper_broker_rejects_aggregate_protective_stops_above_exposure():
    broker = PaperDirectionalBroker({"BTC/USDT": 100})
    orders = PaperDirectionalOrderAdapter(broker, "spot")
    protection = PaperDirectionalProtectionAdapter(broker, "spot")
    orders.fetch_spot_base_balance("BTC/USDT")
    orders.place_entry("BTC/USDT", "buy", 0.1, _market_plan(), "entry-aggregate")
    protection.place_stop_market("BTC/USDT", "sell", 0.06, 90, True, "stop-a")
    with pytest.raises(ValueError, match="remaining simulated exposure"):
        protection.place_stop_market("BTC/USDT", "sell", 0.05, 89, True, "stop-b")
