import pytest

from ccxt_directional_order_adapter import CCXTDirectionalOrderAdapter
from directional_execution import ExecutionPlan


class FakeExchange:
    id = "mexc"

    def __init__(self):
        self.orders = []
        self.position_qty = 0.01
        self.spot_total = 0.01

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
        if order_type == "market" and side == "sell" and not params.get("reduceOnly", False):
            self.spot_total = max(0.0, self.spot_total - amount)
        if order_type == "market" and params.get("reduceOnly", False):
            self.position_qty = max(0.0, self.position_qty - amount * 0.001)
        return order

    def fetch_order(self, order_id, symbol):
        return next(order for order in self.orders if order["id"] == order_id)

    def cancel_order(self, order_id, symbol):
        order = self.fetch_order(order_id, symbol)
        order["status"] = "canceled"
        return order

    def fetch_positions(self, symbols):
        return [{"symbol": symbols[0], "side": "short", "contracts": self.position_qty / 0.001}]

    def fetch_balance(self):
        return {"total": {"BTC": self.spot_total}}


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


class FlatPlaceholderExchange(FakeExchange):
    """OKX answers a flat symbol with a zero-contract row whose side is None."""

    def fetch_positions(self, symbols):
        return [{"symbol": symbols[0], "side": None, "contracts": 0.0}]


def test_close_position_treats_flat_placeholder_row_as_already_flat():
    # Live 2026-12-15: this raised "perpetual position side is unavailable", so
    # a flat position stayed in EMERGENCY_EXIT and halted entries.
    adapter = CCXTDirectionalOrderAdapter(FlatPlaceholderExchange(), "linear_perpetual")
    order, flat = adapter.close_position("TQQQ/USDT:USDT", "SHORT", 0.9)
    assert order is None
    assert flat is True


def test_close_position_still_fails_closed_when_an_open_row_has_no_side():
    class OpenRowWithoutSide(FakeExchange):
        def fetch_positions(self, symbols):
            return [{"symbol": symbols[0], "side": None, "contracts": 9.0}]

    adapter = CCXTDirectionalOrderAdapter(OpenRowWithoutSide(), "linear_perpetual")
    with pytest.raises(RuntimeError, match="position side is unavailable"):
        adapter.close_position("TQQQ/USDT:USDT", "SHORT", 0.9)


def test_spot_close_verifies_base_balance_and_fails_closed_without_balance_api():
    exchange = FakeExchange()
    adapter = CCXTDirectionalOrderAdapter(exchange, "spot")
    order, flat = adapter.close_position("BTC/USDT", "LONG", 0.01, 0.0)
    assert order["side"] == "sell"
    assert flat is True

    class NoBalance(FakeExchange):
        fetch_balance = None

    with pytest.raises(RuntimeError, match="balance endpoint unavailable"):
        CCXTDirectionalOrderAdapter(NoBalance(), "spot").close_position(
            "BTC/USDT", "LONG", 0.01, 0.0
        )


def test_spot_base_balance_treats_omitted_currency_as_zero_and_rejects_invalid_values():
    class OmittedBase(FakeExchange):
        def fetch_balance(self):
            return {"total": {"USDT": 25.0}}

    adapter = CCXTDirectionalOrderAdapter(OmittedBase(), "spot")
    # Venues omit zero balances, so an absent base is a zero baseline.
    assert adapter.fetch_spot_base_balance("BTC/USDT") == 0.0

    class NegativeBase(FakeExchange):
        def fetch_balance(self):
            return {"total": {"BTC": -1.0}}

    with pytest.raises(RuntimeError, match="invalid spot total balance"):
        CCXTDirectionalOrderAdapter(NegativeBase(), "spot").fetch_spot_base_balance(
            "BTC/USDT"
        )


def test_spot_close_sells_nothing_when_venue_omits_an_unheld_base():
    class OmittedBase(FakeExchange):
        def fetch_balance(self):
            return {"total": {"USDT": 25.0}}

    order, flat = CCXTDirectionalOrderAdapter(OmittedBase(), "spot").close_position(
        "BTC/USDT", "LONG", 0.01, 0.0
    )
    assert order is None
    assert flat is True


def test_spot_close_treats_unsellable_dust_as_flat_after_selling():
    # Live evidence: OKX ENA sell left 0.00064 ENA against a 0.01 amount
    # precision, which no market order can ever sell; that residue must not
    # keep the close unverified forever.
    class DustyFeeExchange(FakeExchange):
        def market(self, symbol):
            return {"contractSize": 0.001, "base": "BTC", "precision": {"amount": 0.01}}

        def amount_to_precision(self, symbol, amount):
            return str(round(amount, 2))

        def create_order(self, symbol, order_type, side, amount, price, params):
            order = super().create_order(symbol, order_type, side, amount, price, params)
            self.spot_total = 0.00064  # fee/rounding residue
            return order

    adapter = CCXTDirectionalOrderAdapter(DustyFeeExchange(), "spot")
    order, flat = adapter.close_position("BTC/USDT", "LONG", 0.5, 0.0)
    assert order is not None and flat is True


def test_spot_close_returns_already_flat_when_only_dust_remains():
    class DustOnlyExchange(FakeExchange):
        def market(self, symbol):
            return {"contractSize": 0.001, "base": "BTC", "precision": {"amount": 0.01}}

        def amount_to_precision(self, symbol, amount):
            return str(round(amount, 2))

    exchange = DustOnlyExchange()
    exchange.spot_total = 0.00064
    adapter = CCXTDirectionalOrderAdapter(exchange, "spot")
    order, flat = adapter.close_position("BTC/USDT", "LONG", 0.5, 0.0)
    # No order is placed for dust that cannot be sold; the position is flat.
    assert order is None and flat is True
    assert exchange.orders == []


def test_spot_close_stays_unverified_when_sellable_balance_remains():
    class PartialFillExchange(FakeExchange):
        def market(self, symbol):
            return {"contractSize": 0.001, "base": "BTC", "precision": {"amount": 0.01}}

        def amount_to_precision(self, symbol, amount):
            return str(round(amount, 2))

        def create_order(self, symbol, order_type, side, amount, price, params):
            order = super().create_order(symbol, order_type, side, amount, price, params)
            self.spot_total = 0.02  # still one sellable step
            return order

    adapter = CCXTDirectionalOrderAdapter(PartialFillExchange(), "spot")
    order, flat = adapter.close_position("BTC/USDT", "LONG", 0.5, 0.0)
    assert order is not None and flat is False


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



def test_spot_reduce_refuses_to_sell_pre_existing_inventory():
    exchange = FakeExchange()
    exchange.spot_total = 0.01
    adapter = CCXTDirectionalOrderAdapter(exchange, "spot")
    with pytest.raises(RuntimeError, match="bot-owned spot inventory is insufficient"):
        adapter.reduce_position("BTC/USDT", "LONG", 0.01, 0.005)
    assert exchange.orders == []



def test_reduce_position_canceled_order_refetch_uses_requested_quantity():
    class PendingReduce(FakeExchange):
        def create_order(self, symbol, order_type, side, amount, price, params):
            order = super().create_order(symbol, order_type, side, amount, price, params)
            order["status"] = "open"
            order["filled"] = amount * 0.5
            return order

    exchange = PendingReduce()
    adapter = CCXTDirectionalOrderAdapter(exchange, "linear_perpetual")

    order = adapter.reduce_position("BTC/USDT:USDT", "SHORT", 0.01)

    assert order.status == "canceled"
    assert order.filled_quantity == pytest.approx(0.005)
    assert exchange.orders[-1]["info"]["reduceOnly"] is True


def test_mexc_numeric_side_from_raw_response_is_normalized_to_buy_sell():
    class NumericSideExchange(FakeExchange):
        def create_order(self, symbol, order_type, side, amount, price, params):
            order = super().create_order(symbol, order_type, side, amount, price, params)
            # MEXC's raw contract payload reports side 3 for an open short and
            # omits the CCXT-normalized side string.
            order["side"] = None
            order["info"]["side"] = 3
            return order

    exchange = NumericSideExchange()
    adapter = CCXTDirectionalOrderAdapter(exchange, "linear_perpetual")
    plan = ExecutionPlan(True, "MARKET", "SELL", 0.01, None, "urgency_market")

    placed = adapter.place_entry("BTC/USDT:USDT", "sell", 0.01, plan, "entry-num")
    assert placed.side == "sell"
    # fetch_order passes no hint, so the numeric venue code must decode.
    fetched = adapter.fetch_order(placed.order_id, "BTC/USDT:USDT", 0.01)
    assert fetched.side == "sell"


def test_mexc_numeric_close_side_maps_close_short_to_buy():
    class NumericSideExchange(FakeExchange):
        def create_order(self, symbol, order_type, side, amount, price, params):
            order = super().create_order(symbol, order_type, side, amount, price, params)
            order["side"] = None
            order["info"]["side"] = 2  # close short
            return order

    adapter = CCXTDirectionalOrderAdapter(NumericSideExchange(), "linear_perpetual")
    order, flat = adapter.close_position("BTC/USDT:USDT", "SHORT", 0.01)
    assert flat is True
    normalized = adapter.fetch_order(str(order["id"]), "BTC/USDT:USDT", 0.01)
    assert normalized.side == "buy"


def test_market_entry_uses_settled_order_payload_for_fee_accounting():
    class FeeOnFetchExchange(FakeExchange):
        def fetch_order(self, order_id, symbol):
            order = super().fetch_order(order_id, symbol)
            order["fee"] = {"currency": "USDT", "cost": 0.0123}
            order["fees"] = [{"currency": "USDT", "cost": 0.0123}]
            return order

    exchange = FeeOnFetchExchange()
    adapter = CCXTDirectionalOrderAdapter(exchange, "linear_perpetual")
    plan = ExecutionPlan(True, "MARKET", "SELL", 0.01, None, "urgency_market")
    order = adapter.place_entry("BTC/USDT:USDT", "sell", 0.01, plan, "entry-fee")
    assert order.raw_response["fees"][0]["cost"] == 0.0123
