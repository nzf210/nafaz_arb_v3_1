"""Regression tests for cancel-race fills and bounded hedge retries."""

from unittest.mock import MagicMock

import pytest

from execution import DeltaNeutralExecutor


def test_leg_a_refreshes_final_fill_after_cancel_race():
    client = MagicMock()
    client.create_order.return_value = {
        "id": "entry-a", "filled": 0.6, "status": "open"
    }
    client.fetch_order.return_value = {
        "id": "entry-a", "filled": 0.7, "status": "canceled"
    }
    executor = DeltaNeutralExecutor(exchanges={"okx": client})

    order, filled, cancelled = executor._place_leg_a(
        "okx", client, "BTC/USDT", "buy", 1.0, 100.0
    )

    assert cancelled is True
    assert filled == pytest.approx(0.7)
    assert order["status"] == "canceled"
    client.cancel_order.assert_called_once_with("entry-a", "BTC/USDT")
    client.fetch_order.assert_called_once_with("entry-a", "BTC/USDT")


def test_leg_b_retry_uses_only_remaining_qty_after_cancel_race_fill():
    client = MagicMock()
    client.create_order.side_effect = [
        {"id": "entry-b-1", "filled": 0.5, "status": "open"},
        {"id": "entry-b-2", "filled": 0.4, "average": 102.0, "status": "closed"},
    ]
    client.fetch_order.return_value = {
        "id": "entry-b-1", "filled": 0.6, "average": 100.5, "status": "canceled"
    }
    client.fetch_order_book.return_value = {
        "bids": [[102.0, 5.0]], "asks": [[102.1, 5.0]]
    }
    executor = DeltaNeutralExecutor(max_leg_b_retries=1)

    filled, order, error = executor._fill_leg_b_with_retries(
        "okx",
        client,
        "BTC/USDT",
        "sell",
        1.0,
        101.0,
        price_a=100.0,
        side_a="buy",
        leg_a={"exchange": "okx", "market_type": "spot"},
        leg_b={"exchange": "okx", "market_type": "spot"},
    )

    assert filled == pytest.approx(1.0)
    assert order["id"] == "entry-b-2"
    assert order["filled"] == pytest.approx(1.0)
    assert order["average"] == pytest.approx(101.1)
    assert len(order["attempt_orders"]) == 2
    assert error is None
    assert client.create_order.call_args_list[0].args[3] == pytest.approx(1.0)
    assert client.create_order.call_args_list[1].args[3] == pytest.approx(0.4)
    client.cancel_order.assert_called_once_with("entry-b-1", "BTC/USDT")


def test_leg_b_market_retry_fails_closed_when_executable_book_is_missing():
    client = MagicMock()
    client.create_order.return_value = {
        "id": "entry-b-1", "filled": 0.5, "status": "open"
    }
    client.fetch_order.return_value = {
        "id": "entry-b-1", "filled": 0.5, "status": "canceled"
    }
    client.fetch_order_book.side_effect = RuntimeError("book unavailable")
    client.fetch_ticker.side_effect = RuntimeError("ticker unavailable")
    executor = DeltaNeutralExecutor(max_leg_b_retries=2)

    filled, order, error = executor._fill_leg_b_with_retries(
        "okx",
        client,
        "BTC/USDT",
        "sell",
        1.0,
        101.0,
        price_a=100.0,
        side_a="buy",
        leg_a={"exchange": "okx", "market_type": "spot"},
        leg_b={"exchange": "okx", "market_type": "spot"},
    )

    assert filled == pytest.approx(0.5)
    assert order["id"] == "entry-b-1"
    assert "aborted_market_retry_fail_closed" in error
    client.create_order.assert_called_once()


def test_leg_a_cancel_failure_is_not_reported_as_cancelled():
    client = MagicMock()
    client.create_order.return_value = {
        "id": "entry-a", "filled": 0.5, "status": "open"
    }
    client.cancel_order.side_effect = RuntimeError("cancel rejected")
    client.fetch_order.return_value = {
        "id": "entry-a", "filled": 0.5, "status": "open"
    }
    executor = DeltaNeutralExecutor(exchanges={"okx": client})

    _, filled, cancelled = executor._place_leg_a(
        "okx", client, "BTC/USDT", "buy", 1.0, 100.0
    )

    assert filled == pytest.approx(0.5)
    assert cancelled is False


def test_entry_fee_aggregation_includes_all_retry_orders():
    from execution import _resolve_entry_order_fees

    order = {
        "attempt_orders": [
            {"id": "b-1", "filled": 0.6, "average": 100.0,
             "fee": {"cost": 0.1, "currency": "USDT"}},
            {"id": "b-2", "filled": 0.4, "average": 101.0,
             "fee": {"cost": 0.2, "currency": "USDT"}},
        ],
    }

    total, source = _resolve_entry_order_fees(
        MagicMock(), "okx", "BTC/USDT", order
    )

    assert total == pytest.approx(0.3)
    assert source == "actual"


def test_entry_fee_aggregation_fails_closed_if_one_retry_fee_is_missing():
    from execution import _resolve_entry_order_fees

    client = MagicMock()
    client.fetch_order_trades = None
    client.fetch_my_trades.return_value = []
    order = {
        "attempt_orders": [
            {"id": "b-1", "filled": 0.6, "average": 100.0,
             "fee": {"cost": 0.1, "currency": "USDT"}},
            {"id": "b-2", "filled": 0.4, "average": 101.0},
        ],
    }

    total, source = _resolve_entry_order_fees(
        client, "okx", "BTC/USDT", order
    )

    assert total is None
    assert source == "missing"


def test_leg_b_timeout_is_ambiguous_and_never_retried():
    client = MagicMock()
    client.create_order.side_effect = TimeoutError("exchange request timed out")
    executor = DeltaNeutralExecutor(max_leg_b_retries=2)

    filled, order, error = executor._fill_leg_b_with_retries(
        "okx",
        client,
        "BTC/USDT",
        "sell",
        1.0,
        101.0,
        price_a=100.0,
        side_a="buy",
        leg_a={"exchange": "okx", "market_type": "spot"},
        leg_b={"exchange": "okx", "market_type": "spot"},
    )

    assert filled == 0
    assert order is None
    assert error.startswith("entry_order_submission_uncertain:")
    client.create_order.assert_called_once()


def test_leg_b_unverified_cancel_stops_retries():
    client = MagicMock()
    client.create_order.return_value = {
        "id": "entry-b-open", "filled": 0.4, "status": "open"
    }
    client.fetch_order.return_value = {
        "id": "entry-b-open", "filled": 0.4, "status": "open"
    }
    executor = DeltaNeutralExecutor(max_leg_b_retries=2)

    filled, order, error = executor._fill_leg_b_with_retries(
        "okx",
        client,
        "BTC/USDT",
        "sell",
        1.0,
        101.0,
        price_a=100.0,
        side_a="buy",
        leg_a={"exchange": "okx", "market_type": "spot"},
        leg_b={"exchange": "okx", "market_type": "spot"},
    )

    assert filled == pytest.approx(0.4)
    assert order["id"] == "entry-b-open"
    assert error.startswith("entry_order_state_unverified:")
    client.create_order.assert_called_once()
def test_leg_a_unverified_cancel_blocks_hedge():
    client_a = MagicMock()
    client_a.create_order.return_value = {
        "id": "entry-a-open", "filled": 0.3, "status": "open"
    }
    client_a.fetch_order.return_value = {
        "id": "entry-a-open", "filled": 0.3, "status": "open"
    }
    executor = DeltaNeutralExecutor(exchanges={"okx": client_a})

    order, filled, cancelled = executor._place_leg_a(
        "okx", client_a, "BTC/USDT", "buy", 1.0, 100.0
    )

    assert order["status"] == "open"
    assert filled == pytest.approx(0.3)
    assert cancelled is False
    assert executor._order_is_terminal(order) is False


def test_full_leg_a_fill_requires_terminal_exchange_status():
    client = MagicMock()
    client.create_order.return_value = {
        "id": "entry-a-unknown", "filled": 1.0, "status": "open"
    }
    client.fetch_order.return_value = {
        "id": "entry-a-unknown", "filled": 1.0, "status": "open"
    }
    executor = DeltaNeutralExecutor(exchanges={"okx": client})

    order, filled, _ = executor._place_leg_a(
        "okx", client, "BTC/USDT", "buy", 1.0, 100.0
    )

    assert filled == pytest.approx(1.0)
    assert executor._order_is_terminal(order) is False

