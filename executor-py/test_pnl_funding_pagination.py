"""Focused regression tests for paginated funding settlement history."""

import pytest
from unittest.mock import MagicMock

from pnl import get_real_leg_funding, _clear_funding_cache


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

    def fetch_page(symbol, since=None, limit=None):
        assert limit == 50
        if since == opened_ms:
            return first_page
        if since == 50 * 3_600_000 + 1:
            return second_page
        return []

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
    assert mock_client.fetch_funding_history.call_count == 3
    assert mock_client.fetch_funding_history.call_args_list[1].kwargs["since"] == (
        50 * 3_600_000 + 1
    )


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

