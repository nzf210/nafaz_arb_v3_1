import pytest

from ccxt_directional_order_adapter import CCXTDirectionalOrderAdapter
from directional_execution import ExecutionPlan


class FakeExchange:
    id = "mexc"

    def __init__(self):
        self.orders = []
        self.position_qty = 0.01

    def market(self, symbol):
        return {"contractSize": 0.001, "base": "BTC"}

    def amount_to_precision(self, symbol, amount):
        return str(round(amount, 3))

    def create_order(self, symbol, order_type, side, amount, price, params):
        order = {
            "id": f"order-{len(self.orders) + 1}",
            "symbol": symbol,
            "type": order_type,
            "side": side,
            "amount": amount,
            "filled": amount if order_type == "market" else amount * 0.5,
            "average": price or 50000,
            "status": "closed" if order_type == "market" else "open",
            "clientOrderId": params.get("clientOrderId", ""),
            "info": {"reduceOnly": params.get("reduceOnly", False)},
        }
        self.orders.append(order)
        return order

    def fetch_order(self, order_id, symbol):
        return next(order for order in self.orders if order["id"] == order_id)

    def cancel_order(self, order_id, symbol):
        order = self.fetch_order(order_id, symbol)
        order["status"] = "canceled"
        return order

    def fetch_positions(self, symbols):
        return [{"symbol": symbols[0], "side": "short", "contracts": 0}]

    def fetch_balance(self):
        return {"total": {"BTC": 0}}


def test_linear_perpetual_entry_converts_base_quantity_to_contracts():
    exchange = FakeExchange()
    adapter = CCXTDirectionalOrderAdapter(exchange, "linear_perpetual")
    plan = ExecutionPlan(True, "MARKET", "SELL", 0.01, None, "urgency_market")
    order = adapter.place_entry("BTC/USDT:USDT", "sell", 0.01, plan, "entry-1")
    assert exchange.orders[0]["amount"] == 10
    assert order.requested_quantity == pytest.approx(0.01)
    assert order.filled_quantity == pytest.approx(0.01)
    assert order.side == "sell"


def test_limit_entry_is_post_only_and_cancel_fetch_normalizes_partial_fill():
    exchange = FakeExchange()
    adapter = CCXTDirectionalOrderAdapter(exchange, "spot")
    plan = ExecutionPlan(True, "LIMIT", "BUY", 1, 99.9, "passive_limit")
    order = adapter.place_entry("BTC/USDT", "buy", 1, plan, "entry-2")
    assert exchange.orders[0]["type"] == "limit"
    assert exchange.orders[0]["info"].get("reduceOnly", False) is False
    assert order.filled_quantity == pytest.approx(0.5)
    cancelled = adapter.cancel_entry(order.order_id, "BTC/USDT")
    assert cancelled.status == "canceled"


def test_close_position_uses_reduce_only_and_verifies_flat_futures():
    exchange = FakeExchange()
    adapter = CCXTDirectionalOrderAdapter(exchange, "linear_perpetual")
    order, flat = adapter.close_position("BTC/USDT:USDT", "SHORT", 0.01)
    assert order["side"] == "buy"
    assert order["info"]["reduceOnly"] is True
    assert flat is True


def test_spot_close_verifies_base_balance_and_fails_closed_without_balance_api():
    exchange = FakeExchange()
    adapter = CCXTDirectionalOrderAdapter(exchange, "spot")
    order, flat = adapter.close_position("BTC/USDT", "LONG", 0.01)
    assert order["side"] == "sell"
    assert flat is True

    class NoBalance(FakeExchange):
        fetch_balance = None

    order, flat = CCXTDirectionalOrderAdapter(NoBalance(), "spot").close_position(
        "BTC/USDT", "LONG", 0.01
    )
    assert flat is False


def test_reduce_position_is_close_only_and_normalizes_partial_quantity():
    exchange = FakeExchange()
    adapter = CCXTDirectionalOrderAdapter(exchange, "linear_perpetual")
    order = adapter.reduce_position("BTC/USDT:USDT", "SHORT", 0.01)
    assert exchange.orders[-1]["side"] == "buy"
    assert exchange.orders[-1]["info"]["reduceOnly"] is True
    assert order.filled_quantity == pytest.approx(0.01)


def test_cash_spot_cannot_reduce_a_short_position():
    adapter = CCXTDirectionalOrderAdapter(FakeExchange(), "spot")
    with pytest.raises(ValueError, match="LONG"):
        adapter.reduce_position("BTC/USDT", "SHORT", 0.01)
