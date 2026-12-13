import pytest

from ccxt_directional_protection import CCXTTriggerProtectionAdapter
from directional_protection import verify_protective_order


class FakeCCXTExchange:
    def __init__(self, market=None, order=None):
        self.market_data = market or {"contractSize": 0.001}
        self.order = order or {}
        self.created = None

    def feature_value(self, symbol, method, feature):
        return feature in ("triggerPrice", "reduceOnly")

    def market(self, symbol):
        return self.market_data

    def amount_to_precision(self, symbol, amount):
        return str(round(amount, 3))

    def create_order(self, symbol, order_type, side, amount, price, params):
        self.created = (symbol, order_type, side, amount, price, params)
        return self.order

    def fetch_order(self, order_id, symbol):
        return self.order


def test_mexc_style_linear_perpetual_stop_uses_contracts_and_reduce_only():
    exchange = FakeCCXTExchange(order={
        "id": "stop-1", "symbol": "BTC/USDT:USDT", "type": "market",
        "side": "sell", "amount": 10, "triggerPrice": 49000,
        "reduceOnly": True, "status": "open",
    })
    adapter = CCXTTriggerProtectionAdapter(exchange, "linear_perpetual")
    order = adapter.place_stop_market("BTC/USDT:USDT", "sell", 0.01, 49000, True, "cid-1")
    assert exchange.created[3] == 10
    assert exchange.created[5]["reduceOnly"] is True
    assert exchange.created[5]["triggerDirection"] == "descending"
    assert order.quantity == pytest.approx(0.01)
    assert order.reduce_only is True
    assert adapter.fetch_stop_order("stop-1", "BTC/USDT:USDT").order_id == "stop-1"


def test_cash_spot_stop_is_sell_only_and_normalized_close_only():
    exchange = FakeCCXTExchange(order={
        "id": "spot-stop", "symbol": "BTC/USDT", "type": "market",
        "side": "sell", "amount": 0.01, "triggerPrice": 49000, "status": "open",
    })
    adapter = CCXTTriggerProtectionAdapter(exchange, "spot")
    order = adapter.place_stop_market("BTC/USDT", "sell", 0.01, 49000, True, "cid-spot")
    assert order.reduce_only is True
    assert exchange.created[5]["triggerDirection"] == "descending"


def test_protection_adapter_fails_closed_when_trigger_feature_is_not_supported():
    class Unsupported(FakeCCXTExchange):
        def feature_value(self, symbol, method, feature):
            return False

    adapter = CCXTTriggerProtectionAdapter(Unsupported(), "linear_perpetual")
    with pytest.raises(RuntimeError, match="triggerPrice support"):
        adapter.place_stop_market("BTC/USDT:USDT", "sell", 0.01, 49000, True, "cid")


def test_cancel_stop_order_requires_terminal_cancel_confirmation():
    class CancelExchange(FakeCCXTExchange):
        def __init__(self, status):
            super().__init__(order={"id": "stop-1", "status": status})

        def cancel_order(self, order_id, symbol):
            return {"id": order_id}

    assert CCXTTriggerProtectionAdapter(
        CancelExchange("canceled"), "linear_perpetual"
    ).cancel_stop_order("stop-1", "BTC/USDT:USDT")
    assert not CCXTTriggerProtectionAdapter(
        CancelExchange("open"), "linear_perpetual"
    ).cancel_stop_order("stop-1", "BTC/USDT:USDT")


def _ccxt_like_exchange(exchange_id, order):
    """Mimics ccxt 4.5.x: triggerPrice is advertised, reduceOnly never is."""

    class CcxtLike(FakeCCXTExchange):
        id = exchange_id

        def feature_value(self, symbol, method, feature):
            return True if feature == "triggerPrice" else None

    return CcxtLike(order=order)


@pytest.mark.parametrize("exchange_id", ["okx", "mexc"])
def test_linear_stop_places_on_exchanges_that_omit_reduce_only_feature(exchange_id):
    exchange = _ccxt_like_exchange(exchange_id, {
        "id": "stop-real", "symbol": "BTC/USDT:USDT", "type": "market",
        "side": "sell", "amount": 10, "triggerPrice": 49000, "status": "open",
    })
    adapter = CCXTTriggerProtectionAdapter(exchange, "linear_perpetual")
    order = adapter.place_stop_market("BTC/USDT:USDT", "sell", 0.01, 49000, True, "cid-real")
    assert exchange.created[5]["reduceOnly"] is True
    assert order.order_id == "stop-real"
    assert order.reduce_only is True


def test_explicit_ccxt_reduce_only_denial_is_respected():
    class Denied(FakeCCXTExchange):
        id = "mexc"

        def feature_value(self, symbol, method, feature):
            return False if feature == "reduceOnly" else True

    adapter = CCXTTriggerProtectionAdapter(Denied(), "linear_perpetual")
    with pytest.raises(RuntimeError, match="reduceOnly support"):
        adapter.place_stop_market("BTC/USDT:USDT", "sell", 0.01, 49000, True, "cid-denied")


def test_linear_stop_still_fails_closed_for_unverified_exchange():
    exchange = _ccxt_like_exchange("unknownvenue", {
        "id": "stop-x", "symbol": "BTC/USDT:USDT", "type": "market",
        "side": "sell", "amount": 10, "triggerPrice": 49000, "status": "open",
    })
    adapter = CCXTTriggerProtectionAdapter(exchange, "linear_perpetual")
    with pytest.raises(RuntimeError, match="reduceOnly support"):
        adapter.place_stop_market("BTC/USDT:USDT", "sell", 0.01, 49000, True, "cid-x")


def test_mexc_close_side_code_counts_as_reduce_only_on_fetch():
    class MexcFetch(FakeCCXTExchange):
        id = "mexc"

        def feature_value(self, symbol, method, feature):
            return feature == "triggerPrice"

    exchange = MexcFetch(order={
        "id": "stop-close", "symbol": "BTC/USDT:USDT", "type": "market",
        "side": 2, "amount": 10, "triggerPrice": 49000, "status": "open",
    })
    adapter = CCXTTriggerProtectionAdapter(exchange, "linear_perpetual")
    fetched = adapter.fetch_stop_order("stop-close", "BTC/USDT:USDT")
    assert fetched.reduce_only is True
    verified, reason = verify_protective_order(
        fetched, "SHORT", 0.01, 49000, price_tolerance=0.0
    )
    assert verified, reason


def test_mexc_numeric_protective_order_side_is_normalized():
    class MexcExchange(FakeCCXTExchange):
        id = "mexc"

    exchange = MexcExchange(order={
        "id": "stop-num", "symbol": "BTC/USDT:USDT", "type": "market",
        "side": 3, "amount": 10, "triggerPrice": 49000,
        "reduceOnly": True, "status": "open",
    })
    adapter = CCXTTriggerProtectionAdapter(exchange, "linear_perpetual")
    order = adapter.fetch_stop_order("stop-num", "BTC/USDT:USDT")
    assert order.side == "sell"
