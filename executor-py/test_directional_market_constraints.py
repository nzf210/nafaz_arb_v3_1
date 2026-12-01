import pytest

from directional_market_constraints import CCXTMarketConstraintsProvider


class FakeExchange:
    precisionMode = 2
    DECIMAL_PLACES = 2
    TICK_SIZE = 4
    fees = {"trading": {"taker": 0.001}}

    def __init__(self, market):
        self._market = market

    def market(self, symbol):
        return self._market


def test_spot_market_constraints_use_exchange_precision_and_round_trip_costs():
    exchange = FakeExchange({
        "active": True, "spot": True, "precision": {"amount": 3, "price": 2},
        "limits": {"amount": {"min": 0.001}, "cost": {"min": 5}},
        "taker": 0.001,
    })
    provider = CCXTMarketConstraintsProvider(
        {("okx", "spot"): exchange}, max_slippage_pct=0.1, funding_buffer_pct=0.05
    )
    result = provider.constraints("okx", "BTC/USDT", "spot", 100)
    assert result.quantity_step == pytest.approx(0.001)
    assert result.contract_multiplier == 1
    assert result.minimum_quantity == 0.001
    assert result.minimum_notional_usdt == 5
    assert result.cost_per_unit_usdt == pytest.approx(0.4)
    assert result.base_quantity_step == pytest.approx(0.001)
    assert result.base_minimum_quantity == pytest.approx(0.001)
    assert result.price_tick_size == pytest.approx(0.01)


def test_linear_perpetual_requires_linear_swap_and_contract_size():
    exchange = FakeExchange({
        "active": True, "swap": True, "linear": True, "contractSize": 0.001,
        "precision": {"amount": 0, "price": 2}, "limits": {"amount": {"min": 1}, "cost": {"min": 5}},
        "taker": 0.0006,
    })
    provider = CCXTMarketConstraintsProvider(
        {("mexc", "linear_perpetual"): exchange}, 0.1, 0.05
    )
    result = provider.constraints("mexc", "BTC/USDT:USDT", "linear_perpetual", 100)
    assert result.contract_multiplier == 0.001
    assert result.quantity_step == 1
    assert result.cost_per_unit_usdt == pytest.approx(0.00037)
    assert result.base_quantity_step == pytest.approx(0.001)
    assert result.base_minimum_quantity == pytest.approx(0.001)


def test_unsupported_precision_mode_fails_closed():
    exchange = FakeExchange({
        "active": True, "spot": True, "precision": {"amount": 3, "price": 2},
        "limits": {}, "taker": 0.001,
    })
    exchange.precisionMode = 3
    provider = CCXTMarketConstraintsProvider({("okx", "spot"): exchange}, 0.1, 0)
    with pytest.raises(RuntimeError, match="precision mode"):
        provider.constraints("okx", "BTC/USDT", "spot", 100)
