"""
Comprehensive tests for:
1. UTC funding settlement schedule boundaries (count_expected_settlements)
2. get_real_leg_funding confirmed_zero vs missing_history
3. Actual close timestamp handling during late finalization
4. Adaptive net-edge execution guard (fail-closed and dynamic cost threshold)
5. DB persistence and idempotency
"""

import pytest
import time
from unittest.mock import MagicMock
from execution import DeltaNeutralExecutor
from watchdog import RiskWatchdog
from pnl import (
    count_expected_settlements,
    get_real_leg_funding,
    calculate_position_funding,
    estimate_net_exit_pnl,
    get_taker_fee_rate,
    is_spot_leg,
    _clear_funding_cache,
)


@pytest.fixture(autouse=True)
def reset_funding_cache():
    _clear_funding_cache()



def test_leg_b_retry_aborted_on_negative_net_edge():
    """
    Leg A bought at 100.00.
    Initial spread was 0.20% (Leg B price 100.20).
    Market on B moves: top bid drops to 100.08 (+0.08% gross spread).
    Even though gross spread (+0.08%) is positive and > -0.5%,
    required costs (entry fees ~0.13% + exit fees ~0.13% + slippage 0.05% + buffer 0.05% = 0.36%)
    mean Net Edge is -0.28% (NEGATIVE!).
    The guard must abort the market retry to prevent executing into a guaranteed loss.
    """
    mock_client = MagicMock()
    mock_client.cancel_order.return_value = {"status": "canceled"}
    mock_client.create_order.return_value = {"id": "ord_lim_1", "filled": 0.0, "status": "open"}
    mock_client.fetch_order_book.return_value = {
        "bids": [[100.08, 10.0]],
        "asks": [[100.10, 10.0]],
    }
    executor = DeltaNeutralExecutor()
    executor.max_leg_b_retries = 1

    filled_b, order_b, err = executor._fill_leg_b_with_retries(
        ex_b="mexc",
        client_b=mock_client,
        sym_b="TEST/USDT:USDT",
        side_b="sell",
        target_qty_b=1.0,
        price_b=100.20,
        price_a=100.00,
        side_a="buy",
        leg_a={"exchange": "okx", "market_type": "spot"},
        leg_b={"exchange": "mexc", "symbol": "TEST/USDT:USDT"},
        min_net_edge=0.0005,
    )

    assert filled_b == 0.0
    assert "aborted_market_retry_adverse_edge" in str(err)
    assert "net_edge=" in str(err)


def test_leg_b_retry_fail_closed_when_price_unverifiable():
    """
    If fetch_order_book and fetch_ticker throw an exception or return empty,
    the guard must fail-closed (abort market retry) instead of blindly submitting market order.
    """
    mock_client = MagicMock()
    mock_client.cancel_order.return_value = {"status": "canceled"}
    mock_client.create_order.return_value = {"id": "ord_lim_1", "filled": 0.0, "status": "open"}
    mock_client.fetch_order_book.side_effect = Exception("network timeout connecting to exchange B")
    mock_client.fetch_ticker.side_effect = Exception("network timeout")

    executor = DeltaNeutralExecutor()
    executor.max_leg_b_retries = 1

    filled_b, order_b, err = executor._fill_leg_b_with_retries(
        ex_b="mexc",
        client_b=mock_client,
        sym_b="TEST/USDT:USDT",
        side_b="sell",
        target_qty_b=1.0,
        price_b=100.20,
        price_a=100.00,
        side_a="buy",
    )

    assert filled_b == 0.0
    assert "aborted_market_retry_fail_closed" in str(err)


def test_leg_b_retry_fail_closed_when_price_a_missing_or_invalid():
    """
    If price_a is missing (None) or non-positive (<= 0), the guard MUST immediately
    abort the market retry without executing, failing closed with a clear reason.
    """
    mock_client = MagicMock()
    mock_client.cancel_order.return_value = {"status": "canceled"}
    mock_client.create_order.return_value = {"id": "ord_lim_1", "filled": 0.0, "status": "open"}
    executor = DeltaNeutralExecutor()
    executor.max_leg_b_retries = 1

    # Case 1: price_a is None
    filled_b, order_b, err = executor._fill_leg_b_with_retries(
        ex_b="mexc",
        client_b=mock_client,
        sym_b="TEST/USDT:USDT",
        side_b="sell",
        target_qty_b=1.0,
        price_b=100.20,
        price_a=None,
        side_a="buy",
    )
    assert filled_b == 0.0
    assert "aborted_market_retry_fail_closed: invalid comparison parameters" in str(err)

    # Case 2: price_a <= 0
    filled_b, order_b, err = executor._fill_leg_b_with_retries(
        ex_b="mexc",
        client_b=mock_client,
        sym_b="TEST/USDT:USDT",
        side_b="sell",
        target_qty_b=1.0,
        price_b=100.20,
        price_a=-5.0,
        side_a="buy",
    )
    assert filled_b == 0.0
    assert "aborted_market_retry_fail_closed: invalid comparison parameters" in str(err)

    # Case 3: price_a is NaN
    filled_b, order_b, err = executor._fill_leg_b_with_retries(
        ex_b="mexc",
        client_b=mock_client,
        sym_b="TEST/USDT:USDT",
        side_b="sell",
        target_qty_b=1.0,
        price_b=100.20,
        price_a=float("nan"),
        side_a="buy",
    )
    assert filled_b == 0.0
    assert "aborted_market_retry_fail_closed: invalid comparison parameters" in str(err)

    # Case 4: price_a is Infinity
    filled_b, order_b, err = executor._fill_leg_b_with_retries(
        ex_b="mexc",
        client_b=mock_client,
        sym_b="TEST/USDT:USDT",
        side_b="sell",
        target_qty_b=1.0,
        price_b=100.20,
        price_a=float("inf"),
        side_a="buy",
    )
    assert filled_b == 0.0
    assert "aborted_market_retry_fail_closed: invalid comparison parameters" in str(err)


def test_leg_b_retry_fail_closed_when_side_missing_or_invalid():
    """
    If side_a or side_b is missing or not in ('buy', 'sell'), the guard MUST abort market retry.
    """
    mock_client = MagicMock()
    mock_client.cancel_order.return_value = {"status": "canceled"}
    mock_client.create_order.return_value = {"id": "ord_lim_1", "filled": 0.0, "status": "open"}
    executor = DeltaNeutralExecutor()
    executor.max_leg_b_retries = 1

    # side_a is None
    filled_b, order_b, err = executor._fill_leg_b_with_retries(
        ex_b="mexc",
        client_b=mock_client,
        sym_b="TEST/USDT:USDT",
        side_b="sell",
        target_qty_b=1.0,
        price_b=100.20,
        price_a=100.0,
        side_a=None,
    )
    assert filled_b == 0.0
    assert "aborted_market_retry_fail_closed: invalid comparison parameters" in str(err)

    # side_a is invalid string
    filled_b, order_b, err = executor._fill_leg_b_with_retries(
        ex_b="mexc",
        client_b=mock_client,
        sym_b="TEST/USDT:USDT",
        side_b="sell",
        target_qty_b=1.0,
        price_b=100.20,
        price_a=100.0,
        side_a="arbitrary_side",
    )
    assert filled_b == 0.0
    assert "aborted_market_retry_fail_closed: invalid comparison parameters" in str(err)

    # side_b is invalid string
    filled_b, order_b, err = executor._fill_leg_b_with_retries(
        ex_b="mexc",
        client_b=mock_client,
        sym_b="TEST/USDT:USDT",
        side_b="invalid_side",
        target_qty_b=1.0,
        price_b=100.20,
        price_a=100.0,
        side_a="buy",
    )
    assert filled_b == 0.0
    assert "aborted_market_retry_fail_closed: invalid comparison parameters" in str(err)


def test_leg_b_retry_fail_closed_when_curr_b_nan_or_inf():
    """
    If orderbook/ticker returns NaN or Inf for curr_b, the guard must fail closed.
    """
    mock_client = MagicMock()
    mock_client.cancel_order.return_value = {"status": "canceled"}
    mock_client.create_order.return_value = {"id": "ord_lim_1", "filled": 0.0, "status": "open"}
    mock_client.fetch_order_book.return_value = {"bids": [[float("nan"), 10.0]]}
    mock_client.fetch_ticker.return_value = {"bid": float("nan")}
    executor = DeltaNeutralExecutor()
    executor.max_leg_b_retries = 1

    filled_b, order_b, err = executor._fill_leg_b_with_retries(
        ex_b="mexc",
        client_b=mock_client,
        sym_b="TEST/USDT:USDT",
        side_b="sell",
        target_qty_b=1.0,
        price_b=100.20,
        price_a=100.0,
        side_a="buy",
    )
    assert filled_b == 0.0
    assert "aborted_market_retry_fail_closed: cannot verify book/ticker" in str(err)


def test_leg_b_retry_proceeds_when_net_edge_positive():
    """
    Leg A bought at 100.00.
    Leg B bid is 100.80 (+0.80% gross spread).
    Required spread is ~0.36%. Net edge is +0.44% (POSITIVE).
    Retry attempt 1 should proceed and execute market order.
    """
    mock_client = MagicMock()
    mock_client.cancel_order.return_value = {"status": "canceled"}
    # Attempt 0 (limit) returns unfilled:
    # Attempt 1 (market) fills:
    def create_order(symbol, ord_type, side, amount, price=None, params=None):
        if ord_type == "limit":
            return {"id": "ord_lim_1", "filled": 0.0, "status": "open"}
        return {"id": "ord_mkt_2", "filled": 1.0, "status": "closed", "average": 100.80}

    mock_client.create_order.side_effect = create_order
    mock_client.fetch_order_book.return_value = {
        "bids": [[100.80, 10.0]],
        "asks": [[100.82, 10.0]],
    }
    mock_client.fetch_positions.return_value = [{"symbol": "TEST/USDT:USDT", "contracts": 1.0}]

    executor = DeltaNeutralExecutor()
    executor.max_leg_b_retries = 1

    filled_b, order_b, err = executor._fill_leg_b_with_retries(
        ex_b="mexc",
        client_b=mock_client,
        sym_b="TEST/USDT:USDT",
        side_b="sell",
        target_qty_b=1.0,
        price_b=100.80,
        price_a=100.00,
        side_a="buy",
    )

    assert filled_b == 1.0
    assert order_b is not None
    assert order_b.get("id") == "ord_mkt_2"


# --- 5. Symbol safety & fee hierarchy ---

def test_is_spot_leg_symbol_safety():
    assert is_spot_leg({"market_type": "spot", "symbol": "BTC/USDT"}) is True
    assert is_spot_leg({"market_type": "linear_perpetual", "symbol": "BTC/USDT:USDT"}) is False
    assert is_spot_leg({"symbol": "BTC/USDT:USDT"}) is False
    assert is_spot_leg({"symbol": "BTC-USDT-SWAP"}) is False
    assert is_spot_leg({"symbol": "BTC/USDT"}) is True
    # Ambiguous symbol without slash or type: must NOT assume spot
    assert is_spot_leg({"symbol": "BTCUSDT"}) is False


def test_get_taker_fee_rate_override():
    # Direct per-leg override takes priority
    leg = {"exchange": "okx", "market_type": "spot", "taker_fee_rate": 0.0003}
    assert get_taker_fee_rate(leg) == pytest.approx(0.0003)

    # Ambiguous symbol gets conservative perp rate
    ambig_leg = {"exchange": "okx", "symbol": "XYZ"}
    assert get_taker_fee_rate(ambig_leg) == pytest.approx(0.0005)


# --- 6. Actual fill timestamp tracking in unwind ---

