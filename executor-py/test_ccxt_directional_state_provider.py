import pytest

from ccxt_directional_state_provider import CCXTDirectionalExchangeStateProvider


class FakeExchange:
    def __init__(self, market, balance=None, positions=None):
        self._market = market
        self.balance = balance or {}
        self.positions = positions or []

    def market(self, symbol):
        return self._market

    def fetch_balance(self):
        return self.balance

    def fetch_positions(self, symbols):
        return self.positions


class FakeProtection:
    def fetch_stop_order(self, order_id, symbol):
        return (order_id, symbol)


def test_spot_reconciliation_uses_bot_owned_inventory_delta_not_total_wallet_balance():
    exchange = FakeExchange(
        {"base": "BTC"},
        {"total": {"BTC": 0.35}},
    )
    provider = CCXTDirectionalExchangeStateProvider(
        {("okx", "spot"): exchange}, {("okx", "spot"): FakeProtection()},
        {("okx", "BTC/USDT"): "spot"},
    )
    positions = provider.fetch_positions("okx", "BTC/USDT", 0.30)
    assert len(positions) == 1
    assert positions[0].quantity == pytest.approx(0.05)


def test_spot_reconciliation_fails_closed_without_baseline_or_if_balance_below_baseline():
    exchange = FakeExchange({"base": "BTC"}, {"total": {"BTC": 0.2}})
    provider = CCXTDirectionalExchangeStateProvider(
        {("okx", "spot"): exchange}, {}, {("okx", "BTC/USDT"): "spot"}
    )
    with pytest.raises(RuntimeError, match="baseline"):
        provider.fetch_positions("okx", "BTC/USDT")
    with pytest.raises(RuntimeError, match="below"):
        provider.fetch_positions("okx", "BTC/USDT", 0.3)


def test_spot_reconciliation_treats_omitted_base_currency_as_zero_holdings():
    # MEXC/OKX omit assets with a zero balance; an unheld base is not a failure.
    exchange = FakeExchange({"base": "ENA"}, {"total": {"USDT": 50.0}})
    provider = CCXTDirectionalExchangeStateProvider(
        {("mexc", "spot"): exchange}, {}, {("mexc", "ENA/USDT"): "spot"},
    )
    assert provider.fetch_positions("mexc", "ENA/USDT", 0.0) == []
    with pytest.raises(RuntimeError, match="below"):
        provider.fetch_positions("mexc", "ENA/USDT", 5.0)


def test_flat_placeholder_row_without_side_is_flat_not_an_error():
    # OKX returns one row per requested symbol even when flat: contracts=0,
    # side=None. Live 2026-12-15 that raised "position side missing" and kept
    # a flat position stuck in EMERGENCY_EXIT, halting entries.
    exchange = FakeExchange(
        {"contractSize": 1.0},
        positions=[{"symbol": "TQQQ/USDT:USDT", "side": None, "contracts": 0.0}],
    )
    provider = CCXTDirectionalExchangeStateProvider(
        {("okx", "linear_perpetual"): exchange}, {},
        {("okx", "TQQQ/USDT:USDT"): "linear_perpetual"},
    )
    assert provider.fetch_positions("okx", "TQQQ/USDT:USDT") == []


def test_open_row_without_side_still_fails_closed():
    exchange = FakeExchange(
        {"contractSize": 1.0},
        positions=[{"symbol": "TQQQ/USDT:USDT", "side": None, "contracts": 0.9}],
    )
    provider = CCXTDirectionalExchangeStateProvider(
        {("okx", "linear_perpetual"): exchange}, {},
        {("okx", "TQQQ/USDT:USDT"): "linear_perpetual"},
    )
    with pytest.raises(RuntimeError, match="position side missing"):
        provider.fetch_positions("okx", "TQQQ/USDT:USDT")


def test_perpetual_positions_convert_contracts_to_base_quantity():
    exchange = FakeExchange(
        {"contractSize": 0.001},
        positions=[{"symbol": "BTC/USDT:USDT", "side": "SHORT", "contracts": 20}],
    )
    provider = CCXTDirectionalExchangeStateProvider(
        {("mexc", "linear_perpetual"): exchange}, {},
        {("mexc", "BTC/USDT:USDT"): "linear_perpetual"},
    )
    positions = provider.fetch_positions("mexc", "BTC/USDT:USDT")
    assert positions[0].side == "SHORT"
    assert positions[0].quantity == pytest.approx(0.02)


def test_stop_lookup_uses_market_route_adapter():
    exchange = FakeExchange({"base": "BTC"}, {"total": {"BTC": 0}})
    protection = FakeProtection()
    provider = CCXTDirectionalExchangeStateProvider(
        {("okx", "spot"): exchange}, {("okx", "spot"): protection},
        {("okx", "BTC/USDT"): "spot"},
    )
    assert provider.fetch_stop_order("okx", "stop-1", "BTC/USDT") == ("stop-1", "BTC/USDT")
