"""Focused tests for fee completeness and funding provenance guards."""

import pytest
from unittest.mock import MagicMock

from pnl import resolve_funding_usdt, calculate_position_funding
from execution_unwind import UnwindMixin, _aggregate_order_trade_fees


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
    from execution_unwind import UnwindMixin, _aggregate_order_trade_fees

    client = MagicMock()
    client.fetch_order_trades = None
    client.fetch_my_trades.return_value = [
        {"id": "trade-1", "order": "close-1", "price": 100.0, "amount": 1.0, "fee": {"cost": 0.1, "currency": "USDT"}},
        {"id": "trade-2", "order": "close-1", "price": 101.0, "amount": 1.0, "fee": None},
    ]
    mixin = UnwindMixin()
    mixin.exchanges = {"okx": client}
    order = {"id": "close-1", "timestamp": 1_700_000_000_000, "filled": 2.0, "average": 100.5}

    mixin._refresh_close_prices(
        order, None, {"leg_a": {"exchange": "okx", "symbol": "BTC/USDT"}}
    )

    assert order.get("fee") is None


def test_close_fee_backfill_sums_all_supported_trade_fee_currencies():
    from execution_unwind import UnwindMixin

    client = MagicMock()
    client.fetch_order_trades = None
    client.fetch_my_trades.return_value = [
        {"id": "trade-3", "order": "close-2", "price": 100.0, "amount": 1.0, "fee": {"cost": 0.1, "currency": "USDT"}},
        {"id": "trade-4", "order": "close-2", "price": 100.0, "amount": 1.0, "fee": {"cost": 0.001, "currency": "BTC"}},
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




def _unknown_fee_realized_case(fallback_estimated_fees):
    from pnl import compute_realized_pnl

    position = {
        "qty": 1.0,
        "leg_a": {
            "exchange": "okx", "symbol": "BTC/USDT", "side": "buy",
            "market_type": "spot", "entry_avg_price": 100.0,
        },
        "leg_b": {
            "exchange": "okx", "symbol": "BTC/USDT:USDT", "side": "sell",
            "market_type": "perp", "entry_avg_price": 100.0,
        },
    }
    unwind = {
        "closed_qty_a": 1.0,
        "closed_qty_b": 1.0,
        "order_a": {
            "status": "closed", "filled": 1.0, "average": 101.0,
            "fee": {"cost": 0.01, "currency": "UNKNOWN"},
        },
        "order_b": {
            "status": "closed", "filled": 1.0, "average": 99.0,
            "fee": {"cost": 0.01, "currency": "UNKNOWN"},
        },
        "funding_usdt": 0.0,
        "funding_source": "settlement",
    }
    return compute_realized_pnl(
        position, unwind, fallback_estimated_fees=fallback_estimated_fees
    )


def test_unknown_fee_token_without_estimation_makes_realized_pnl_incomplete():
    result = _unknown_fee_realized_case(fallback_estimated_fees=False)

    assert result["realized_pnl_usdt"] == pytest.approx(2.0)
    assert result["fees_usdt"] is None
    assert result["fee_status"] == "unavailable"
    assert result["pnl_status"] == "incomplete"
    assert result["net_pnl_usdt"] is None


def test_unknown_fee_token_can_only_produce_estimated_not_verified_pnl():
    result = _unknown_fee_realized_case(fallback_estimated_fees=True)

    assert result["realized_pnl_usdt"] == pytest.approx(2.0)
    assert result["fee_status"] == "estimated"
    assert result["pnl_status"] == "estimated"
    assert result["net_pnl_usdt"] is not None
    assert result["fee_source_a"] == "estimated"
    assert result["fee_source_b"] == "estimated"



def test_order_trade_fee_backfill_deduplicates_repeated_trade_ids():
    trade = {
        "id": "trade-unique",
        "order": "close-3",
        "price": 100.0,
        "fee": {"cost": 0.1, "currency": "USDT"},
        "amount": 1.0,
    }

    total = _aggregate_order_trade_fees(
        [trade, dict(trade)], "close-3", {"average": 100.0, "filled": 1.0}, "BTC/USDT"
    )

    assert total == pytest.approx(0.1)


def test_order_trade_fee_backfill_rejects_trade_without_stable_id():
    trades = [{
        "order": "close-4",
        "price": 100.0,
        "amount": 1.0,
        "fee": {"cost": 0.1, "currency": "USDT"},
    }]

    assert _aggregate_order_trade_fees(
        trades, "close-4", {"average": 100.0, "filled": 1.0}, "BTC/USDT"
    ) is None


def test_order_trade_fee_backfill_rejects_conflicting_duplicate_ids():
    first = {
        "id": "trade-conflict", "order": "close-5", "price": 100.0, "amount": 1.0,
        "fee": {"cost": 0.1, "currency": "USDT"},
    }
    second = {
        "id": "trade-conflict", "order": "close-5", "price": 100.0, "amount": 1.0,
        "fee": {"cost": 0.2, "currency": "USDT"},
    }

    assert _aggregate_order_trade_fees(
        [first, second], "close-5", {"average": 100.0, "filled": 1.0}, "BTC/USDT"
    ) is None



def test_order_trade_fee_backfill_rejects_incomplete_fill_quantity():
    trades = [{
        "id": "trade-partial",
        "order": "close-6",
        "price": 100.0,
        "amount": 0.5,
        "fee": {"cost": 0.1, "currency": "USDT"},
    }]

    assert _aggregate_order_trade_fees(
        trades, "close-6", {"average": 100.0, "filled": 1.0}, "BTC/USDT"
    ) is None



def test_close_fee_backfill_prefers_order_scoped_trade_history():
    client = MagicMock()
    client.fetch_order_trades.return_value = [{
        "id": "trade-order-scoped",
        "order": "close-7",
        "price": 100.0,
        "amount": 1.0,
        "fee": {"cost": 0.1, "currency": "USDT"},
    }]
    mixin = UnwindMixin()
    mixin.exchanges = {"okx": client}
    order = {
        "id": "close-7",
        "timestamp": 1_700_000_000_000,
        "filled": 1.0,
        "average": 100.0,
    }

    mixin._refresh_close_prices(
        order, None, {"leg_a": {"exchange": "okx", "symbol": "BTC/USDT:USDT"}}
    )

    assert order["fee"] == {"currency": "USDT", "cost": pytest.approx(0.1)}
    client.fetch_order_trades.assert_called_once_with(
        "close-7", "BTC/USDT:USDT", since=1_699_999_940_000, limit=100,
        params={"paginate": True, "paginationCalls": 100}
    )
    client.fetch_my_trades.assert_not_called()



def test_okx_order_trade_backfill_fails_closed_at_pagination_cap():
    from execution_unwind import _fetch_close_order_trades

    client = MagicMock()
    client.fetch_order_trades.return_value = [{}] * 10_000

    assert _fetch_close_order_trades(
        client, "okx", "close-8", "BTC/USDT:USDT", 1
    ) is None
    client.fetch_order_trades.assert_called_once_with(
        "close-8", "BTC/USDT:USDT", since=1, limit=100,
        params={"paginate": True, "paginationCalls": 100},
    )


@pytest.mark.parametrize("interval", [None, 0, -1, 1.5, "invalid"])
def test_funding_is_unavailable_without_a_valid_persisted_interval(interval):
    position = {
        "opened_at_ms": 1_000,
        "qty": 1.0,
        "leg_a": {
            "exchange": "okx",
            "symbol": "BTC/USDT:USDT",
            "side": "buy",
            "current_funding_rate": 0.001,
            "interval_hours": interval,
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


def test_order_fee_rejects_missing_currency_instead_of_assuming_usdt():
    from pnl import order_fee_usdt

    assert order_fee_usdt(
        {"fee": {"cost": 0.25}},
        fill_price=100.0,
        symbol="BTC/USDT",
    ) is None


def test_entry_fee_rejects_missing_currency_instead_of_assuming_usdt():
    from pnl import compute_realized_pnl

    position = {
        "qty": 1.0,
        "leg_a": {
            "exchange": "okx",
            "symbol": "BTC/USDT",
            "side": "buy",
            "market_type": "spot",
            "entry_avg_price": 100.0,
            "entry_fee": 0.1,
        },
        "leg_b": {
            "exchange": "okx",
            "symbol": "BTC/USDT:USDT",
            "side": "sell",
            "market_type": "perp",
            "entry_avg_price": 100.0,
            "entry_fee_usdt": 0.0,
        },
    }
    unwind = {
        "closed_qty_a": 1.0,
        "closed_qty_b": 1.0,
        "order_a": {
            "status": "closed", "filled": 1.0, "average": 101.0,
            "fee": {"cost": 0.0, "currency": "USDT"},
        },
        "order_b": {
            "status": "closed", "filled": 1.0, "average": 99.0,
            "fee": {"cost": 0.0, "currency": "USDT"},
        },
        "funding_usdt": 0.0,
        "funding_source": "settlement",
    }

    result = compute_realized_pnl(position, unwind)

    assert result["fee_status"] == "unavailable"
    assert result["pnl_status"] == "incomplete"
    assert result["net_pnl_usdt"] is None
