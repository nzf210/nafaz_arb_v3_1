"""Exchange reduce-only close guarantees for perpetual positions."""

from unittest.mock import MagicMock

import pytest

from execution import DeltaNeutralExecutor


def test_perpetual_close_always_sets_reduce_only():
    client = MagicMock()
    client.create_order.return_value = {"id": "close-1"}
    mixin = DeltaNeutralExecutor()

    result = mixin._create_close_order(
        "okx", client, "BTC/USDT:USDT", "sell", 0.25
    )

    assert result["id"] == "close-1"
    client.create_order.assert_called_once_with(
        "BTC/USDT:USDT", "market", "sell", 0.25, None, {"reduceOnly": True}
    )


def test_perpetual_close_fails_closed_when_reduce_only_is_rejected():
    client = MagicMock()
    client.create_order.side_effect = TypeError("unexpected params")
    mixin = DeltaNeutralExecutor()

    with pytest.raises(RuntimeError, match="refusing an unsafe non-reduce-only close"):
        mixin._create_close_order(
            "mexc", client, "BTC/USDT:USDT", "sell", 0.25
        )

    client.create_order.assert_called_once()
    assert client.create_order.call_args.args[-1] == {"reduceOnly": True}


def test_perpetual_close_retries_position_side_without_dropping_reduce_only():
    client = MagicMock()
    client.create_order.side_effect = [
        Exception("posSide required"),
        {"id": "close-2"},
    ]
    mixin = DeltaNeutralExecutor()

    result = mixin._create_close_order(
        "okx", client, "BTC/USDT:USDT", "buy", 0.5
    )

    assert result["id"] == "close-2"
    assert client.create_order.call_args_list[0].args[-1] == {"reduceOnly": True}
    assert client.create_order.call_args_list[1].args[-1] == {
        "reduceOnly": True, "posSide": "short"
    }


def test_spot_close_does_not_send_perpetual_reduce_only_flag():
    client = MagicMock()
    client.create_order.return_value = {"id": "spot-close"}
    mixin = DeltaNeutralExecutor()

    mixin._create_close_order("okx", client, "BTC/USDT", "sell", 0.25)

    client.create_order.assert_called_once_with(
        "BTC/USDT", "market", "sell", 0.25, None
    )
