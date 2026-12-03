"""Historical fee-token conversion tests; candle-derived amounts stay estimated."""

from unittest.mock import MagicMock

import pytest

from execution_unwind import _aggregate_order_trade_fees
from pnl_fee_conversion import convert_fee_to_usdt_historically
from pnl_realized import _leg_pnl


def test_historical_fee_conversion_uses_candle_containing_trade_timestamp():
    client = MagicMock()
    client.fetch_ohlcv.return_value = [[60_000, 190.0, 210.0, 185.0, 200.0, 1000.0]]

    result = convert_fee_to_usdt_historically(
        client, 0.1, "BNB", 119_999
    )

    assert result == pytest.approx((20.0, "historical_conversion"))
    client.fetch_ohlcv.assert_called_once_with(
        "BNB/USDT", timeframe="1m", since=60_000, limit=1
    )


def test_historical_fee_conversion_supports_inverse_quote_pair():
    client = MagicMock()
    client.fetch_ohlcv.side_effect = [
        [],
        [[120_000, 0.0005, 0.0006, 0.0004, 0.0005, 1000.0]],
    ]

    result = convert_fee_to_usdt_historically(
        client, 100.0, "TOKEN", 179_000
    )

    assert result == pytest.approx((200_000.0, "historical_conversion"))
    assert [call.args[0] for call in client.fetch_ohlcv.call_args_list] == [
        "TOKEN/USDT", "USDT/TOKEN"
    ]


@pytest.mark.parametrize(
    "cost,currency,timestamp",
    [(0.1, "BNB", None), (-1, "BNB", 60_000), (0.1, "", 60_000)],
)
def test_historical_fee_conversion_rejects_missing_or_invalid_evidence(
    cost, currency, timestamp
):
    client = MagicMock()
    assert convert_fee_to_usdt_historically(
        client, cost, currency, timestamp
    ) is None
    client.fetch_ohlcv.assert_not_called()


def test_historical_fee_conversion_rejects_misaligned_candle():
    client = MagicMock()
    client.fetch_ohlcv.return_value = [[0, 190.0, 210.0, 185.0, 200.0, 1000.0]]

    assert convert_fee_to_usdt_historically(
        client, 0.1, "BNB", 119_999
    ) is None


def test_exit_trade_fee_aggregation_marks_historical_conversion_estimated():
    client = MagicMock()
    client.fetch_ohlcv.return_value = [[60_000, 190.0, 210.0, 185.0, 200.0, 1000.0]]
    order = {"id": "order-1", "filled": 1.0, "average": 100.0}
    trades = [{
        "id": "trade-1",
        "order": "order-1",
        "timestamp": 119_999,
        "price": 100.0,
        "amount": 1.0,
        "fee": {"cost": 0.1, "currency": "BNB"},
    }]

    total = _aggregate_order_trade_fees(
        trades, "order-1", order, "BTC/USDT", client=client
    )

    assert total == pytest.approx(20.0)
    assert order["fee_source"] == "historical_conversion"


def test_candle_converted_exit_fee_cannot_be_marked_actual_in_realized_pnl():
    leg = {
        "exchange": "okx",
        "symbol": "BTC/USDT",
        "market_type": "spot",
        "side": "buy",
        "entry_avg_price": 100.0,
        "entry_fee_usdt": 1.0,
    }
    order = {
        "status": "closed",
        "filled": 1.0,
        "average": 101.0,
        "fee": {"cost": 20.0, "currency": "USDT"},
        "fee_source": "historical_conversion",
    }

    result = _leg_pnl(leg, order, 1.0)

    assert result[6] == "estimated"
    assert result[8] == "estimated"
