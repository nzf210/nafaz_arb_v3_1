"""Focused tests for fee completeness and funding provenance guards."""

import pytest
from unittest.mock import MagicMock

from pnl import resolve_funding_usdt, calculate_position_funding


def test_funding_amount_without_provenance_is_not_treated_as_settlement():
    funding, available, source = resolve_funding_usdt({"funding_usdt": 0.0})

    assert funding is None
    assert available is False
    assert source == "missing"



def test_order_fee_rejects_unknown_currency_instead_of_understating_fee():
    from pnl import order_fee_usdt

    order = {
        "fees": [
            {"cost": 0.5, "currency": "USDT"},
            {"cost": 2.0, "currency": "UNKNOWN"},
        ]
    }
    assert order_fee_usdt(order, fill_price=100.0, symbol="BTC/USDT") is None


def test_order_fee_rejects_unknown_primary_fee_even_if_fee_list_is_partial():
    from pnl import order_fee_usdt

    order = {
        "fee": {"cost": 1.0, "currency": "UNKNOWN"},
        "fees": [{"cost": 0.25, "currency": "USDT"}],
    }
    assert order_fee_usdt(order, fill_price=100.0, symbol="BTC/USDT") is None


def test_zero_fee_is_currency_independent():
    from pnl import order_fee_usdt, _convert_fee_to_usdt

    assert _convert_fee_to_usdt(0.0, "UNKNOWN") == 0.0
    assert order_fee_usdt(
        {"fee": {"cost": 0.0, "currency": "UNKNOWN"}},
        fill_price=100.0,
        symbol="BTC/USDT",
    ) == 0.0



def test_close_fee_backfill_rejects_partial_trade_fee_history():
    from execution_unwind import UnwindMixin

    client = MagicMock()
    client.fetch_my_trades.return_value = [
        {"order": "close-1", "price": 100.0, "fee": {"cost": 0.1, "currency": "USDT"}},
        {"order": "close-1", "price": 101.0, "fee": None},
    ]
    mixin = UnwindMixin()
    mixin.exchanges = {"okx": client}
    order = {"id": "close-1", "timestamp": 1_000, "filled": 2.0, "average": 100.5}

    mixin._refresh_close_prices(
        order, None, {"leg_a": {"exchange": "okx", "symbol": "BTC/USDT"}}
    )

    assert order.get("fee") is None


def test_close_fee_backfill_sums_all_supported_trade_fee_currencies():
    from execution_unwind import UnwindMixin

    client = MagicMock()
    client.fetch_my_trades.return_value = [
        {"order": "close-2", "price": 100.0, "fee": {"cost": 0.1, "currency": "USDT"}},
        {"order": "close-2", "price": 100.0, "fee": {"cost": 0.001, "currency": "BTC"}},
    ]
    mixin = UnwindMixin()
    mixin.exchanges = {"okx": client}
    order = {"id": "close-2", "timestamp": 1_000, "filled": 2.0, "average": 100.0}

    mixin._refresh_close_prices(
        order, None, {"leg_a": {"exchange": "okx", "symbol": "BTC/USDT"}}
    )

    assert order["fee"]["currency"] == "USDT"
    assert order["fee"]["cost"] == pytest.approx(0.2)



def test_funding_estimate_is_unavailable_without_entry_price():
    position = {
        "opened_at_ms": 1_000,
        "qty": 2.0,
        "leg_a": {
            "exchange": "okx",
            "symbol": "BTC/USDT:USDT",
            "side": "buy",
            "current_funding_rate": 0.001,
        },
        "leg_b": {
            "exchange": "okx",
            "symbol": "BTC/USDT",
            "market_type": "spot",
            "side": "buy",
        },
    }

    funding, available = calculate_position_funding(
        position, exchanges=None, curr_ms=28_801_000
    )

    assert funding is None
    assert available is False

