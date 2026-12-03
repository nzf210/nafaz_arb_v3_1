"""Focused regression tests for paginated funding settlement history."""

import pytest
from unittest.mock import MagicMock

from pnl import get_real_leg_funding, _clear_funding_cache
from pnl_funding_history import (
    _fetch_okx_funding_pages,
    _fetch_bybit_funding_history,
)


@pytest.fixture(autouse=True)
def reset_funding_cache():
    _clear_funding_cache()


def test_get_real_leg_funding_paginates_beyond_exchange_page_limit():
    opened_ms = 1
    closed_ms = 60 * 3_600_000 + 1
    first_page = [
        {"timestamp": hour * 3_600_000, "amount": 0.01}
        for hour in range(1, 51)
    ]
    second_page = [
        {"timestamp": hour * 3_600_000, "amount": 0.01}
        for hour in range(51, 61)
    ]
    mock_client = MagicMock()

    def fetch_page(symbol, since=None, limit=None, params=None):
        assert limit == 50
        page_number = (params or {}).get("page_num")
        return first_page if page_number == 1 else second_page

    mock_client.fetch_funding_history.side_effect = fetch_page

    result = get_real_leg_funding(
        mock_client,
        "mexc",
        "BTC/USDT:USDT",
        opened_ms,
        closed_ms,
        closed_at_ms=closed_ms,
        interval_hours=1,
    )

    assert result == pytest.approx(0.60)
    assert mock_client.fetch_funding_history.call_count == 2
    assert mock_client.fetch_funding_history.call_args_list[0].kwargs["params"] == {"page_num": 1}
    assert mock_client.fetch_funding_history.call_args_list[1].kwargs["params"] == {"page_num": 2}


def test_get_real_leg_funding_fails_closed_when_pagination_cannot_advance():
    opened_ms = 1
    closed_ms = 51 * 3_600_000 + 1
    repeated_page = [
        {"timestamp": hour * 3_600_000, "amount": 0.01}
        for hour in range(1, 51)
    ]
    mock_client = MagicMock()
    mock_client.fetch_funding_history.return_value = repeated_page

    result = get_real_leg_funding(
        mock_client,
        "mexc",
        "BTC/USDT:USDT",
        opened_ms,
        closed_ms,
        closed_at_ms=closed_ms,
        interval_hours=1,
    )

    assert result is None




def test_okx_funding_history_uses_bill_id_cursor():
    first_page = [
        {"id": f"bill-{i}", "timestamp": i * 3_600_000, "amount": 0.01,
         "info": {"billId": f"bill-{i}"}}
        for i in range(1, 101)
    ]
    second_page = [
        {"id": f"bill-{i}", "timestamp": i * 3_600_000, "amount": 0.01,
         "info": {"billId": f"bill-{i}"}}
        for i in range(101, 121)
    ]
    client = MagicMock()
    client.fetch_funding_history.side_effect = [first_page, second_page]

    result = _fetch_okx_funding_pages(client, "BTC/USDT:USDT", 1)

    assert len(result) == 120
    assert client.fetch_funding_history.call_count == 2
    assert client.fetch_funding_history.call_args_list[1].kwargs["params"] == {
        "after": "bill-1",
        "pagingType": "2"
    }


def test_okx_funding_history_fails_closed_without_bill_id_cursor():
    page = [
        {"timestamp": i * 3_600_000, "amount": 0.01}
        for i in range(1, 101)
    ]
    client = MagicMock()
    client.fetch_funding_history.return_value = page

    assert _fetch_okx_funding_pages(client, "BTC/USDT:USDT", 1) is None


def test_bybit_funding_history_uses_ccxt_cursor_pagination():
    expected = [{"timestamp": 1, "amount": 0.01}]
    client = MagicMock()
    client.fetch_funding_history.return_value = expected

    result = _fetch_bybit_funding_history(client, "BTC/USDT:USDT", 1)

    assert result == expected
    client.fetch_funding_history.assert_called_once_with(
        "BTC/USDT:USDT",
        since=1,
        limit=100,
        params={"paginate": True, "paginationCalls": 100, "until": 1 + 7 * 24 * 3_600_000},
    )



def test_mexc_funding_history_rejects_malformed_page_records():
    from pnl_funding_history import _fetch_mexc_funding_pages

    client = MagicMock()
    client.fetch_funding_history.return_value = [{"timestamp": 1}, None]

    assert _fetch_mexc_funding_pages(client, "BTC/USDT:USDT", 1) is None


def test_okx_funding_history_rejects_malformed_page_records():
    client = MagicMock()
    client.fetch_funding_history.return_value = [{"id": "bill-1", "timestamp": 1}, None]

    assert _fetch_okx_funding_pages(client, "BTC/USDT:USDT", 1) is None


def test_bybit_funding_history_rejects_malformed_page_records():
    client = MagicMock()
    client.fetch_funding_history.return_value = [{"timestamp": 1}, None]

    assert _fetch_bybit_funding_history(client, "BTC/USDT:USDT", 1) is None



def test_bybit_funding_history_splits_windows_over_seven_days():
    from pnl_funding_history import BYBIT_MAX_HISTORY_WINDOW_MS

    client = MagicMock()
    client.fetch_funding_history.side_effect = [
        [{"timestamp": 100, "amount": 0.01}],
        [{"timestamp": BYBIT_MAX_HISTORY_WINDOW_MS + 2, "amount": 0.02}],
    ]
    end_ms = BYBIT_MAX_HISTORY_WINDOW_MS + 2

    result = _fetch_bybit_funding_history(
        client, "BTC/USDT:USDT", 1, end_ms
    )

    assert len(result) == 2
    assert client.fetch_funding_history.call_count == 2
    assert client.fetch_funding_history.call_args_list[0].kwargs["since"] == 1
    assert client.fetch_funding_history.call_args_list[0].kwargs["params"]["until"] == BYBIT_MAX_HISTORY_WINDOW_MS + 1
    assert client.fetch_funding_history.call_args_list[1].kwargs["since"] == BYBIT_MAX_HISTORY_WINDOW_MS + 2
    assert client.fetch_funding_history.call_args_list[1].kwargs["params"]["until"] == end_ms



def test_funding_record_validation_requires_timestamp_and_amount():
    from pnl_funding_history import _funding_record_is_valid

    assert _funding_record_is_valid({"timestamp": 1, "amount": 0.0})
    assert not _funding_record_is_valid({"amount": 0.0})
    assert not _funding_record_is_valid({"timestamp": 1})
    assert not _funding_record_is_valid({"timestamp": 1, "amount": "NaN"})
