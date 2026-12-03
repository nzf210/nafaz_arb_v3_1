import pytest
from unittest.mock import MagicMock
from pnl import (
    get_real_leg_funding,
    calculate_position_funding,
    compute_realized_pnl,
    resolve_funding_usdt,
)

def test_get_real_leg_funding_filters_pre_and_post_trade_timestamps():
    mock_exchange = MagicMock()
    mock_exchange.has = {"fetchFundingHistory": True}

    # Opened at 28,000,000 ms (07:46:40 UTC), closed at 29,000,000 ms (08:03:20 UTC), boundary at 28,800,000 (08:00 UTC)
    mock_exchange.fetch_funding_history.return_value = [
        {"id": "1", "timestamp": 25_000_000, "amount": 0.50},    # Before open -> MUST be ignored
        {"id": "2", "timestamp": 28_800_000, "amount": -0.05},  # During trade -> MUST be included
        {"id": "3", "timestamp": 28_800_010, "amount": 0.10},   # During trade -> MUST be included
        {"id": "4", "timestamp": 35_000_000, "amount": 0.20},   # After close -> MUST be ignored
    ]

    # Test during trade (no closed_at_ms)
    funding_open = get_real_leg_funding(
        mock_exchange,
        ex_name="mexc",
        symbol="BLUR/USDT:USDT",
        opened_at_ms=28_000_000,
        curr_ms=29_200_000,
        closed_at_ms=None
    )
    # Expected: -0.05 + 0.10 = 0.05 (id 2, 3)
    assert funding_open == pytest.approx(0.05)

    # Test with closed_at_ms
    funding_closed = get_real_leg_funding(
        mock_exchange,
        ex_name="mexc",
        symbol="BLUR2/USDT:USDT",  # Different symbol to avoid cache
        opened_at_ms=28_000_000,
        curr_ms=30_000_000,
        closed_at_ms=29_000_000
    )
    # Expected: -0.05 + 0.10 = 0.05 (id 2, 3 only)
    assert funding_closed == pytest.approx(0.05)


def test_calculate_position_funding():
    ex_a = MagicMock()
    ex_a.fetch_funding_history.return_value = [
        {"id": "1", "timestamp": 25_000_000, "amount": 1.00},   # Ignored (< 28_000_000)
        {"id": "2", "timestamp": 28_800_000, "amount": -0.02},  # Included (08:00 UTC boundary)
    ]

    ex_b = MagicMock()
    ex_b.fetch_funding_history.return_value = [
        {"id": "10", "timestamp": 25_000_000, "amount": 2.00},  # Ignored (< 28_000_000)
        {"id": "20", "timestamp": 28_800_000, "amount": 0.05},  # Included (08:00 UTC boundary)
    ]

    position = {
        "opened_at_ms": 28_000_000,
        "qty": 10.0,
        "leg_a": {
            "exchange": "okx",
            "symbol": "WLFI/USDT:USDT",
            "side": "buy",
        },
        "leg_b": {
            "exchange": "mexc",
            "symbol": "WLFI/USDT:USDT",
            "side": "sell",
        },
    }

    total, available = calculate_position_funding(
        position=position,
        exchanges={"okx": ex_a, "mexc": ex_b},
        curr_ms=29_200_000,
        closed_at_ms=29_000_000,
    )

    assert available is True
    # -0.02 + 0.05 = 0.03
    assert total == pytest.approx(0.03)


def test_compute_realized_pnl_fallback_fees():
    position = {
        "qty": 100.0,
        "leg_a": {
            "exchange": "okx",
            "symbol": "BLUR/USDT:USDT",
            "side": "buy",
            "price": 0.2500,
            "entry_avg_price": 0.2500,
            "entry_fee": None,
        },
        "leg_b": {
            "exchange": "mexc",
            "symbol": "BLUR/USDT:USDT",
            "side": "sell",
            "price": 0.2510,
            "entry_avg_price": 0.2510,
            "entry_fee": None,
        },
    }
    
    result = {
        "closed_qty_a": 100.0,
        "closed_qty_b": 100.0,
        "verified_flat": True,
        "order_a": {
            "average": 0.2505,  # Leg A buy 0.2500 -> sell 0.2505: +0.05 USDT gross
            "filled": 100.0,
            "fee": None,
        },
        "order_b": {
            "average": 0.2508,  # Leg B sell 0.2510 -> buy 0.2508: +0.02 USDT gross
            "filled": 100.0,
            "fee": None,
        },
        "funding_usdt": 0.0,
        "funding_source": "settlement",
    }
    
    # 1. With fallback_estimated_fees=False (legacy behavior preserves None)
    pnl_no_fallback = compute_realized_pnl(position, result, fallback_estimated_fees=False)
    assert pnl_no_fallback["fees_usdt"] is None
    assert pnl_no_fallback["net_pnl_usdt"] is None
    assert pnl_no_fallback["fee_status"] == "unavailable"
    assert pnl_no_fallback["realized_pnl_usdt"] == pytest.approx(0.07)  # 0.05 + 0.02
    
    # 2. With fallback_estimated_fees=True (audit fix)
    pnl_fallback = compute_realized_pnl(position, result, fallback_estimated_fees=True)
    assert pnl_fallback["fees_usdt"] is not None
    assert pnl_fallback["net_pnl_usdt"] is not None
    assert pnl_fallback["fee_status"] == "estimated"
    assert pnl_fallback["pnl_status"] == "estimated"
    assert pnl_fallback["fee_source_a"] == "estimated"
    assert pnl_fallback["fee_source_b"] == "estimated"
    
    # OKX taker rate = 0.0005:
    #   Entry: 100 * 0.2500 * 0.0005 = 0.0125
    #   Exit:  100 * 0.2505 * 0.0005 = 0.012525
    #   Leg A fees = 0.025025
    # MEXC taker rate = 0.0008:
    #   Entry: 100 * 0.2510 * 0.0008 = 0.02008
    #   Exit:  100 * 0.2508 * 0.0008 = 0.020064
    #   Leg B fees = 0.040144
    # Total fees = 0.065169
    # Gross = +0.07
    # Net = 0.07 - 0.065169 = +0.004831
    assert pnl_fallback["fees_usdt"] == pytest.approx(0.065169, rel=1e-3)
    assert pnl_fallback["net_pnl_usdt"] == pytest.approx(pnl_fallback["realized_pnl_usdt"] - pnl_fallback["fees_usdt"])


def test_net_pnl_loss_when_gross_smaller_than_fees():
    position = {
        "qty": 100.0,
        "leg_a": {
            "exchange": "okx",
            "symbol": "BLUR/USDT:USDT",
            "side": "buy",
            "price": 0.2500,
            "entry_avg_price": 0.2500,
        },
        "leg_b": {
            "exchange": "mexc",
            "symbol": "BLUR/USDT:USDT",
            "side": "sell",
            "price": 0.2501,
            "entry_avg_price": 0.2501,
        },
    }
    
    # Gross is only +0.0014 USDT (just like the live trade on VPS)
    result = {
        "closed_qty_a": 100.0,
        "closed_qty_b": 100.0,
        "verified_flat": True,
        "order_a": {
            "average": 0.250014,
            "filled": 100.0,
            "fee": None,
        },
        "order_b": {
            "average": 0.2501,
            "filled": 100.0,
            "fee": None,
        },
        "funding_usdt": 0.0,
        "funding_source": "settlement",
    }
    
    pnl = compute_realized_pnl(position, result, fallback_estimated_fees=True)
    # Gross is +0.0014, but fees are ~0.065 USDT
    assert pnl["realized_pnl_usdt"] == pytest.approx(0.0014)
    assert pnl["fees_usdt"] > 0.05
    # Net PnL MUST BE NEGATIVE! It cannot be reported as profit!
    assert pnl["net_pnl_usdt"] < 0


def test_pnl_status_verified_with_actual_fees_and_funding():
    position = {
        "qty": 100.0,
        "leg_a": {
            "exchange": "okx",
            "symbol": "BTC/USDT:USDT",
            "side": "buy",
            "price": 50000.0,
            "entry_avg_price": 50000.0,
            "entry_fee": 1.5,
        },
        "leg_b": {
            "exchange": "bybit",
            "symbol": "BTC/USDT:USDT",
            "side": "sell",
            "price": 50100.0,
            "entry_avg_price": 50100.0,
            "entry_fee": 1.5,
        },
    }
    result = {
        "closed_qty_a": 100.0,
        "closed_qty_b": 100.0,
        "verified_flat": True,
        "order_a": {
            "average": 50200.0,
            "filled": 100.0,
            "fee": {"cost": 1.5, "currency": "USDT"},
        },
        "order_b": {
            "average": 50150.0,
            "filled": 100.0,
            "fee": {"cost": 1.5, "currency": "USDT"},
        },
        "funding_usdt": 0.5,
        "funding_available": True,
        "funding_source": "settlement_history",
    }
    pnl = compute_realized_pnl(position, result)
    assert pnl["pnl_status"] == "verified"
    assert pnl["fee_status"] == "verified"
    assert pnl["fee_source_a"] == "actual"
    assert pnl["fee_source_b"] == "actual"
    assert pnl["funding_source"] == "settlement_history"
    assert pnl["fees_usdt"] == 6.0


def test_get_real_leg_funding_rejects_none_timestamp():
    mock_exchange = MagicMock()
    mock_exchange.has = {"fetchFundingHistory": True}
    mock_exchange.fetch_funding_history.return_value = [
        {"id": "1", "timestamp": None, "amount": 0.50},    # None timestamp -> MUST be rejected
        {"id": "2", "timestamp": 28_800_000, "amount": -0.05},  # Valid timestamp -> MUST be included
    ]

    funding = get_real_leg_funding(
        mock_exchange,
        ex_name="bybit",
        symbol="ETH/USDT:USDT",
        opened_at_ms=28_000_000,
        curr_ms=29_500_000,
        closed_at_ms=29_000_000,
    )
    assert funding == pytest.approx(-0.05)


def test_fee_conversion_non_usdt():
    from pnl import _convert_fee_to_usdt

    # USDT and USDC 1:1
    assert _convert_fee_to_usdt(1.5, "USDT") == pytest.approx(1.5)
    assert _convert_fee_to_usdt(2.0, "USDC") == pytest.approx(2.0)
    # Base asset conversion using fill_price and symbol
    assert _convert_fee_to_usdt(0.001, "BTC", fill_price=50000.0, symbol="BTC/USDT") == pytest.approx(50.0)
    # None cost returns None
    assert _convert_fee_to_usdt(None, "USDT") is None


def test_funding_missing_when_opened_at_ms_zero_or_none():
    pos_no_open_ms = {
        "qty": 100.0,
        "opened_at_ms": 0,
        "leg_a": {"exchange": "okx", "symbol": "BTC/USDT", "market_type": "spot"},
        "leg_b": {"exchange": "mexc", "symbol": "BTC/USDT:USDT", "market_type": "linear_perpetual"},
    }
    funding, available = calculate_position_funding(pos_no_open_ms)
    assert available is False
    assert funding is None


def test_funding_unverified_when_holding_exceeds_interval_but_history_empty():
    # Opened at 0 ms, current at 10 hours (36_000_000 ms), interval is 8 hours
    mock_exchange = MagicMock()
    mock_exchange.has = {"fetchFundingHistory": True}
    mock_exchange.fetch_funding_history.return_value = []  # Empty history when settlement expected!

    funding = get_real_leg_funding(
        mock_exchange,
        ex_name="mexc",
        symbol="BTC/USDT:USDT",
        opened_at_ms=1000,
        curr_ms=36_001_000,
        interval_hours=8,
    )
    # MUST NOT return 0.0 as verified! Must return None to signal unconfirmed data.
    assert funding is None


def test_floating_exit_pnl_never_verified():
    from pnl import estimate_net_exit_pnl

    position = {
        "qty": 10.0,
        "opened_at_ms": 1000,
        "funding_usdt": 0.5,
        "leg_a": {
            "exchange": "okx",
            "symbol": "BTC/USDT",
            "market_type": "spot",
            "side": "buy",
            "entry_avg_price": 50000.0,
            "entry_fee_usdt": 0.4,
        },
        "leg_b": {
            "exchange": "mexc",
            "symbol": "BTC/USDT:USDT",
            "market_type": "linear_perpetual",
            "side": "sell",
            "entry_avg_price": 50100.0,
            "entry_fee_usdt": 0.4,
        },
    }
    prices = {"leg_a": 50050.0, "leg_b": 50080.0}
    res = estimate_net_exit_pnl(position, prices)
    # Exit fees are always estimated on open positions -> pnl_status MUST be "estimated", NEVER "verified"!
    assert res["pnl_status"] == "estimated"
    assert res["data_status"] == "complete"


def test_floating_exit_pnl_uses_per_leg_quantity():
    from pnl import estimate_net_exit_pnl

    position = {
        "qty": 100.0,
        "opened_at_ms": 1000,
        "funding_usdt": 0.0,
        "leg_a": {
            "exchange": "okx",
            "symbol": "BTC/USDT",
            "market_type": "spot",
            "side": "buy",
            "qty": 100.0,
            "entry_avg_price": 50000.0,
            "entry_fee_usdt": 0.0,
        },
        "leg_b": {
            "exchange": "mexc",
            "symbol": "BTC/USDT:USDT",
            "market_type": "linear_perpetual",
            "side": "sell",
            "qty": 90.0,  # Asymmetry: Leg B holds only 90 BTC!
            "entry_avg_price": 50000.0,
            "entry_fee_usdt": 0.0,
        },
    }
    # Price rises by $100 on both legs
    prices = {"leg_a": 50100.0, "leg_b": 50100.0}
    res = estimate_net_exit_pnl(position, prices)
    # Leg A: (50100 - 50000) * 100 * +1 = +10,000 USDT gross
    # Leg B: (50100 - 50000) * 90 * -1 = -9,000 USDT gross
    # Total gross must be +1,000 USDT, NOT 0.0!
    assert res["legs"]["leg_a"]["gross_pnl_usdt"] == pytest.approx(10000.0)
    assert res["legs"]["leg_b"]["gross_pnl_usdt"] == pytest.approx(-9000.0)
    assert res["gross_pnl_usdt"] == pytest.approx(1000.0)


def test_fee_rates_spot_vs_perp():
    from pnl import get_taker_fee_rate

    # OKX: spot=0.0008, perp=0.0005
    assert get_taker_fee_rate({"exchange": "okx", "market_type": "spot"}) == pytest.approx(0.0008)
    assert get_taker_fee_rate({"exchange": "okx", "symbol": "BTC/USDT:USDT"}) == pytest.approx(0.0005)

    # MEXC: spot=0.0005, perp=0.0008
    assert get_taker_fee_rate({"exchange": "mexc", "market_type": "spot"}) == pytest.approx(0.0005)
    assert get_taker_fee_rate({"exchange": "mexc", "symbol": "ETH/USDT:USDT"}) == pytest.approx(0.0008)

    # Bybit: spot=0.0010, perp=0.00055
    assert get_taker_fee_rate({"exchange": "bybit", "market_type": "spot"}) == pytest.approx(0.0010)
    assert get_taker_fee_rate({"exchange": "bybit", "symbol": "SOL/USDT:USDT"}) == pytest.approx(0.00055)


def test_leg_b_retry_adverse_slippage_guard():
    from execution import DeltaNeutralExecutor

    mock_client = MagicMock()
    mock_client.create_order.return_value = {"id": "ord_limit_1", "filled": 0.0, "status": "open"}
    # Market on Exchange B has dumped: best bid is 49000 when Leg A bought at 50000 (-2.0% spread)
    mock_client.fetch_order_book.return_value = {
        "bids": [[49000.0, 10.0]],
        "asks": [[49010.0, 10.0]],
    }
    executor = DeltaNeutralExecutor()
    executor.max_leg_b_retries = 1

    # Leg A bought at 50000, Leg B needs to sell at 49000 (deeply adverse!)
    filled_b, order_b, err = executor._fill_leg_b_with_retries(
        ex_b="mexc",
        client_b=mock_client,
        sym_b="BTC/USDT:USDT",
        side_b="sell",
        target_qty_b=1.0,
        price_b=50100.0,
        price_a=50000.0,
        side_a="buy",
    )
    # Guard should have aborted the retry on attempt 1!
    assert "aborted_market_retry_adverse_edge" in str(err)
    assert filled_b == 0.0





def test_realized_pnl_rejects_reference_price_without_actual_fill():
    position = {
        "qty": 2.0,
        "leg_a": {"side": "buy", "entry_avg_price": 100.0, "entry_fee_usdt": 0.0},
        "leg_b": {"side": "sell", "entry_avg_price": 100.0, "entry_fee_usdt": 0.0},
    }
    unwind = {
        "closed_qty_a": 2.0,
        "closed_qty_b": 2.0,
        "order_a": {"price": 110.0, "filled": 0.0},
        "order_b": {"price": 90.0, "filled": 2.0, "average": 90.0},
        "funding_usdt": 0.0,
    }
    pnl = compute_realized_pnl(position, unwind, fallback_estimated_fees=True)
    assert pnl["pnl_status"] == "incomplete"
    assert pnl["realized_pnl_usdt"] is None


def test_already_flat_leg_is_not_assumed_zero_realized_pnl():
    position = {
        "qty": 2.0,
        "leg_a": {"side": "buy", "entry_avg_price": 100.0, "entry_fee_usdt": 0.0},
        "leg_b": {"side": "sell", "entry_avg_price": 100.0, "entry_fee_usdt": 0.0},
    }
    unwind = {
        "closed_qty_a": 0.0,
        "closed_qty_b": 2.0,
        "order_a": {"status": "already_flat"},
        "order_b": {"filled": 2.0, "average": 99.0, "fee": {"cost": 0.0, "currency": "USDT"}},
        "funding_usdt": 0.0,
    }
    pnl = compute_realized_pnl(position, unwind, fallback_estimated_fees=True)
    assert pnl["pnl_status"] == "incomplete"
    assert pnl["realized_pnl_usdt"] is None
    assert pnl["legs"]["leg_a"]["realized_pnl_usdt"] is None


def test_missing_closed_quantity_is_not_replaced_by_position_quantity():
    from pnl import leg_closed_qty

    position = {"qty": 10.0}
    assert leg_closed_qty(position, {}, "a") == 0.0
    assert leg_closed_qty(position, {"closed_qty_a": 0.0}, "a") == 0.0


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
