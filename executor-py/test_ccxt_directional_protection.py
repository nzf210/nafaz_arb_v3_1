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

    def fetch_order(self, order_id, symbol, params=None):
        return self.order

    def cancel_order(self, order_id, symbol, params=None):
        return {"id": order_id}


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


def test_protective_stop_capability_is_reported_per_market():
    class MexcSpotShape(FakeCCXTExchange):
        def feature_value(self, symbol, method, feature):
            # MEXC cash spot declares triggerPrice: False but supports reduceOnly.
            return feature != "triggerPrice"

    class NoCreate(FakeCCXTExchange):
        create_order = None

    assert CCXTTriggerProtectionAdapter(
        MexcSpotShape(), "spot"
    ).supports_protective_stop("ENA/USDT") is False
    assert CCXTTriggerProtectionAdapter(
        FakeCCXTExchange(), "spot"
    ).supports_protective_stop("BTC/USDT") is True
    assert CCXTTriggerProtectionAdapter(
        NoCreate(), "spot"
    ).supports_protective_stop("BTC/USDT") is False


def test_protection_quantizes_trigger_price_before_placement_and_verification():
    class TickExchange(FakeCCXTExchange):
        def price_to_precision(self, symbol, price):
            return "0.09936"

    exchange = TickExchange(order={
        "id": "algo-tick", "symbol": "BTC/USDT", "type": "trigger",
        "side": "sell", "amount": 1, "triggerPrice": 0.09936, "status": "open",
    })
    adapter = CCXTTriggerProtectionAdapter(exchange, "spot")
    result = __import__("directional_protection").place_and_verify_protective_stop(
        adapter, "BTC/USDT", "LONG", 1, 0.099360845, "tickid"
    )
    assert result.protected is True
    assert exchange.created[5]["triggerPrice"] == 0.09936



    class Unsupported(FakeCCXTExchange):
        def feature_value(self, symbol, method, feature):
            return False

    adapter = CCXTTriggerProtectionAdapter(Unsupported(), "linear_perpetual")
    with pytest.raises(RuntimeError, match="triggerPrice support"):
        adapter.place_stop_market("BTC/USDT:USDT", "sell", 0.01, 49000, True, "cid")


def test_cancel_stop_order_requires_terminal_cancel_confirmation():
    class CancelExchange(FakeCCXTExchange):
        def __init__(self, status):
            super().__init__(order={
                "id": "stop-1", "symbol": "BTC/USDT:USDT", "type": "market",
                "side": "sell", "amount": 10, "triggerPrice": 49000,
                "status": status,
            })

        def cancel_order(self, order_id, symbol, params=None):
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
    if exchange_id == "okx":
        # OKX trigger orders do not support reduceOnly (sCode 51205); the
        # close-only stop is a TP/SL conditional order.
        assert exchange.created[5]["stopLossPrice"] == 49000
        assert exchange.created[5]["reduceOnly"] is True
        assert exchange.created[5]["cxlOnClosePos"] is True
        assert "triggerPrice" not in exchange.created[5]
    else:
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


PLAN_ORDER = {
    "id": "plan-1",
    "symbol": "BTC/USDT:USDT",
    "side": "buy",
    "type": None,
    "amount": 10,
    "triggerPrice": 49000,
    "status": "open",
    "info": {
        "id": "plan-1", "symbol": "BTC_USDT", "side": "2", "vol": "10",
        "state": "1", "orderType": "5", "triggerType": "1",
        "triggerPrice": "49000",
    },
}


class MexcPlanExchange(FakeCCXTExchange):
    id = "mexc"

    def __init__(self, open_orders=None):
        super().__init__(order={"id": "plan-1"})
        self.open_orders = list(open_orders if open_orders is not None else [PLAN_ORDER])
        self.fetch_open_calls = []

    def fetch_open_orders(self, symbol=None, since=None, limit=None, params=None):
        self.fetch_open_calls.append((symbol, params))
        return list(self.open_orders)


def test_mexc_bare_plan_order_echo_is_read_back_before_verification():
    exchange = MexcPlanExchange()
    adapter = CCXTTriggerProtectionAdapter(
        exchange, "linear_perpetual", sleeper=lambda _: None,
    )
    placed = adapter.place_stop_market(
        "BTC/USDT:USDT", "buy", 0.01, 49000, True, "cid-plan"
    )
    # The placement echo only carried an id, so it must not be trusted.
    assert placed.order_id == "plan-1"
    assert placed.status == "pending"
    fetched = adapter.fetch_stop_order("plan-1", "BTC/USDT:USDT")
    assert exchange.fetch_open_calls[-1][1] == {"trigger": True}
    assert fetched.order_type == "stop_market"
    assert fetched.reduce_only is True
    verified, reason = verify_protective_order(
        fetched, "SHORT", 0.01, 49000, price_tolerance=0.0
    )
    assert verified, reason


def test_mexc_plan_order_fetch_retries_a_lagging_trigger_list():
    class Lagging(MexcPlanExchange):
        def __init__(self):
            super().__init__(open_orders=[])
            self.calls = 0

        def fetch_open_orders(self, symbol=None, since=None, limit=None, params=None):
            self.calls += 1
            return [] if self.calls == 1 else [PLAN_ORDER]

    exchange = Lagging()
    adapter = CCXTTriggerProtectionAdapter(
        exchange, "linear_perpetual", sleeper=lambda _: None,
    )
    fetched = adapter.fetch_stop_order("plan-1", "BTC/USDT:USDT")
    assert fetched.order_id == "plan-1"
    assert exchange.calls == 2


def test_mexc_plan_order_cancel_is_confirmed_by_leaving_the_trigger_list():
    exchange = MexcPlanExchange()
    adapter = CCXTTriggerProtectionAdapter(
        exchange, "linear_perpetual", sleeper=lambda _: None,
    )
    exchange.open_orders = []
    assert adapter.cancel_stop_order("plan-1", "BTC/USDT:USDT") is True


def test_okx_trigger_stop_is_fetched_from_the_algo_endpoint():
    class OkxAlgo(FakeCCXTExchange):
        id = "okx"

        def __init__(self):
            super().__init__(order={
                "id": "algo-1", "symbol": "BTC/USDT", "type": "trigger",
                "side": "sell", "amount": 0.01, "triggerPrice": 49000,
                "status": "open",
            })
            self.fetch_params = None

        def fetch_order(self, order_id, symbol, params=None):
            self.fetch_params = params
            return self.order

    exchange = OkxAlgo()
    adapter = CCXTTriggerProtectionAdapter(exchange, "spot")
    fetched = adapter.fetch_stop_order("algo-1", "BTC/USDT")
    assert exchange.fetch_params == {"stop": True}
    assert fetched.order_type == "stop_market"
    verified, reason = verify_protective_order(
        fetched, "LONG", 0.01, 49000, price_tolerance=0.0
    )
    assert verified, reason


def test_okx_algo_read_back_retries_a_lagging_order_index():
    # Live evidence: ENA stop 4187483527073660928 answered 51603 ~200 ms
    # after placement while the algo order was actually live.
    class LaggingOkx(FakeCCXTExchange):
        id = "okx"

        def __init__(self):
            super().__init__(order={
                "id": "algo-1", "symbol": "BTC/USDT", "type": "trigger",
                "side": "sell", "amount": 0.01, "triggerPrice": 49000,
                "status": "open",
            })
            self.calls = 0

        def fetch_order(self, order_id, symbol, params=None):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError('okx {"code":"51603","msg":"Order does not exist"}')
            return self.order

    exchange = LaggingOkx()
    adapter = CCXTTriggerProtectionAdapter(exchange, "spot", sleeper=lambda _: None)
    fetched = adapter.fetch_stop_order("algo-1", "BTC/USDT")
    assert fetched.order_id == "algo-1"
    assert exchange.calls == 2


def test_okx_algo_read_back_does_not_retry_genuine_errors_and_gives_up_after_attempts():
    class BrokenOkx(FakeCCXTExchange):
        id = "okx"

        def __init__(self, error):
            super().__init__(order={})
            self.error = error
            self.calls = 0

        def fetch_order(self, order_id, symbol, params=None):
            self.calls += 1
            raise self.error

    genuine = BrokenOkx(RuntimeError('okx {"code":"51008","msg":"insufficient balance"}'))
    adapter = CCXTTriggerProtectionAdapter(genuine, "spot", sleeper=lambda _: None)
    with pytest.raises(RuntimeError, match="51008"):
        adapter.fetch_stop_order("algo-1", "BTC/USDT")
    assert genuine.calls == 1

    missing = BrokenOkx(RuntimeError('okx {"code":"51603","msg":"Order does not exist"}'))
    adapter = CCXTTriggerProtectionAdapter(missing, "spot", sleeper=lambda _: None)
    with pytest.raises(RuntimeError, match="51603"):
        adapter.fetch_stop_order("algo-1", "BTC/USDT")
    assert missing.calls == adapter.retry_attempts


def test_quantize_quantity_rounds_base_quantity_to_venue_precision():
    # OKX LTC spot stop: requested 1.033971 filled but the algo readback
    # reported a smaller rounded quantity, failing verification and
    # emergency-closing a fresh entry (live 2026-12-15).
    exchange = FakeCCXTExchange(market={"base": "LTC"}, order={})
    adapter = CCXTTriggerProtectionAdapter(exchange, "spot")
    # FakeCCXTExchange rounds to 3 decimals.
    assert adapter.quantize_quantity("LTC/USDT", 1.033971) == pytest.approx(1.034)
    assert exchange.created is None


def test_quantize_quantity_contracts_converts_back_to_base():
    exchange = FakeCCXTExchange(market={"contractSize": 0.01}, order={})
    adapter = CCXTTriggerProtectionAdapter(exchange, "linear_perpetual")
    # 0.012571 base / 0.01 contractSize = 1.2571 contracts -> venue step 0.001
    # in the fake -> 1.257 contracts -> 0.01257 base.
    assert adapter.quantize_quantity("XAU/USDT:USDT", 0.012571) == pytest.approx(0.01257)


class OkxFakeExchange(FakeCCXTExchange):
    id = "okx"


def test_okx_linear_stop_uses_conditional_reduce_only_order():
    # OKX trigger orders reject reduceOnly with sCode 51205 and leave a
    # non-reduce-only stop that can open a reverse leg after the position is
    # flat. The close-only stop must be a conditional TP/SL order carrying
    # reduceOnly=true and cxlOnClosePos=true.
    exchange = OkxFakeExchange(market={"contractSize": 1}, order={
        "id": "algo-1", "symbol": "TQQQ/USDT:USDT", "type": "conditional",
        "side": "buy", "amount": 9, "stopLossPrice": 45.87,
        "reduceOnly": True, "status": "open",
        "info": {"algoId": "algo-1", "ordType": "conditional", "side": "buy",
                 "sz": "9", "slTriggerPx": "45.87", "reduceOnly": "true",
                 "state": "live"},
    })
    adapter = CCXTTriggerProtectionAdapter(exchange, "linear_perpetual")
    order = adapter.place_stop_market("TQQQ/USDT:USDT", "buy", 0.9, 45.87, True, "cid-okx")
    params = exchange.created[5]
    assert params["stopLossPrice"] == 45.87
    assert params["reduceOnly"] is True
    assert params["cxlOnClosePos"] is True
    assert "triggerPrice" not in params
    assert "triggerDirection" not in params
    assert order.reduce_only is True
    assert order.order_id == "algo-1"


def test_okx_conditional_readback_verifies_as_close_only():
    # Real OKX algo readback shape for a conditional stop: reduceOnly is
    # echoed as the string "true" while trigger fields live in slTriggerPx.
    order = OkxFakeExchange(market={"contractSize": 1}, order={
        "id": "4189827022560088064", "symbol": "XAU/USDT:USDT",
        "type": "conditional", "side": "buy", "amount": 2,
        "triggerPrice": None, "stopLossPrice": 3723.4,
        "reduceOnly": True, "status": "open",
        "info": {
            "algoId": "4189827022560088064", "instId": "XAU-USDT-SWAP",
            "ordType": "conditional", "side": "buy", "posSide": "net",
            "sz": "2", "slTriggerPx": "3723.4", "slOrdPx": "-1",
            "reduceOnly": "true", "state": "live",
        },
    })
    adapter = CCXTTriggerProtectionAdapter(order, "linear_perpetual")
    fetched = adapter.fetch_stop_order("4189827022560088064", "XAU/USDT:USDT")
    assert fetched.reduce_only is True
    verified, reason = verify_protective_order(
        fetched, "SHORT", 2, 3723.4, price_tolerance=0.0
    )
    assert verified, reason


def test_okx_legacy_trigger_readback_with_reduce_only_false_is_not_close_only():
    # Live orphan stop 4189827022560088064 read back reduceOnly="false" and
    # had no cxlOnClosePos. It must never be accepted as a close-only stop.
    order = OkxFakeExchange(market={"contractSize": 1}, order={
        "id": "4189827022560088064", "symbol": "XAU/USDT:USDT",
        "type": "trigger", "side": "buy", "amount": 2,
        "triggerPrice": 3723.4, "reduceOnly": False, "status": "open",
        "info": {
            "algoId": "4189827022560088064", "instId": "XAU-USDT-SWAP",
            "ordType": "trigger", "side": "buy", "posSide": "net",
            "sz": "2", "triggerPx": "3723.4", "ordPx": "-1",
            "reduceOnly": "false", "state": "live",
        },
    })
    adapter = CCXTTriggerProtectionAdapter(order, "linear_perpetual")
    fetched = adapter.fetch_stop_order("4189827022560088064", "XAU/USDT:USDT")
    assert fetched.reduce_only is False
    verified, reason = verify_protective_order(
        fetched, "SHORT", 2, 3723.4, price_tolerance=0.0
    )
    assert verified is False
    assert reason == "protective_order_not_reduce_only"


def test_okx_cancel_stop_treats_51400_on_terminal_order_as_resolved():
    class TerminalOkx(FakeCCXTExchange):
        id = "okx"

        def __init__(self, status, filled=0):
            super().__init__(market={"contractSize": 0.001}, order={
                "id": "algo-1", "symbol": "BTC/USDT:USDT",
                "type": "conditional", "side": "sell", "amount": 10,
                "triggerPrice": 49000, "status": status, "filled": filled,
            })

        def cancel_order(self, order_id, symbol, params=None):
            raise RuntimeError(
                'okx {"code":"51400","msg":"Order cancellation failed as '
                'the order has been filled, canceled or does not exist"}'
            )

    filled = CCXTTriggerProtectionAdapter(
        TerminalOkx("closed", filled=10), "linear_perpetual"
    )
    # A filled stop is NOT a successful cancellation: the manager must
    # inspect the fill and record PnL instead of placing another stop.
    assert filled.cancel_stop_order("algo-1", "BTC/USDT:USDT") is False

    canceled = CCXTTriggerProtectionAdapter(
        TerminalOkx("canceled"), "linear_perpetual"
    )
    assert canceled.cancel_stop_order("algo-1", "BTC/USDT:USDT") is True


def test_okx_stop_fill_order_reads_history_fee_and_price():
    class OkxHistory(FakeCCXTExchange):
        id = "okx"

        def __init__(self):
            super().__init__(
                market={"id": "EWY-USDT-SWAP", "swap": True, "contractSize": 1},
                order={},
            )
            self.history_params = None

        def private_get_trade_orders_history(self, params):
            self.history_params = params
            return {"data": [{
                "algoId": "stop-1", "ordId": "ord-1", "accFillSz": "0.4",
                "avgPx": "124.98", "fee": "-0.024996", "feeCcy": "USDT",
                "state": "filled",
            }]}

    exchange = OkxHistory()
    adapter = CCXTTriggerProtectionAdapter(exchange, "linear_perpetual")
    payload = adapter.fetch_stop_fill_order("stop-1", "EWY/USDT:USDT")
    assert payload is not None
    assert payload["filled"] == pytest.approx(0.4)
    assert payload["average"] == pytest.approx(124.98)
    assert payload["fee"]["cost"] == pytest.approx(0.024996)
    assert payload["fee"]["currency"] == "USDT"
    assert exchange.history_params["instId"] == "EWY-USDT-SWAP"


def test_okx_stop_fill_order_does_not_double_convert_ccxt_filled_quantity():
    class OkxClosedOrders(FakeCCXTExchange):
        id = "okx"

        def fetch_closed_orders(self, symbol, since=None, limit=None, params=None):
            return [{
                "id": "ord-2", "symbol": symbol, "filled": 0.01,
                "average": 49000.0, "status": "closed",
                "fee": {"cost": 0.001, "currency": "USDT"},
                "info": {"ordId": "ord-2", "accFillSz": "0.01",
                         "avgPx": "49000", "fee": "-0.001", "feeCcy": "USDT"},
            }]

    exchange = OkxClosedOrders(market={"contractSize": 0.01}, order={})
    adapter = CCXTTriggerProtectionAdapter(exchange, "linear_perpetual")
    payload = adapter.fetch_stop_fill_order("ord-2", "BTC/USDT:USDT")
    # CCXT ``filled`` is already base quantity; do not multiply contractSize.
    assert payload["filled"] == pytest.approx(0.01)
    assert payload["average"] == pytest.approx(49000.0)
