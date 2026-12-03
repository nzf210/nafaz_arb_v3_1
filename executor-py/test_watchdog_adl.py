"""Fail-closed validation for exchange ADL indicator data."""

from unittest.mock import MagicMock

import pytest

from watchdog import RiskWatchdog


@pytest.mark.parametrize("value", [1, 2, 3, 4, 5, "4", "4.0"])
def test_parse_position_adl_accepts_integer_ranks(value):
    watchdog = RiskWatchdog(redis_client=MagicMock())
    assert watchdog._parse_position_adl({"adl": value}) == int(float(value))


@pytest.mark.parametrize("value", [0, 6, -1, 4.5, "4.9", "NaN", "Infinity", True, False, "invalid"])
def test_parse_position_adl_rejects_invalid_or_fractional_ranks(value):
    watchdog = RiskWatchdog(redis_client=MagicMock())
    assert watchdog._parse_position_adl({"adl": value}) is None


def test_extract_leg_adl_rank_returns_unknown_when_exchange_fetch_fails():
    client = MagicMock()
    client.fetch_positions.side_effect = RuntimeError("exchange unavailable")
    watchdog = RiskWatchdog(
        redis_client=MagicMock(),
        exchanges={"okx": client},
    )

    rank = watchdog._extract_leg_adl_rank({
        "exchange": "okx",
        "symbol": "BTC/USDT:USDT",
        "market_type": "linear_perpetual",
    })

    assert rank is None


def test_extract_leg_adl_rank_does_not_require_adl_for_spot_leg():
    watchdog = RiskWatchdog(redis_client=MagicMock())

    rank = watchdog._extract_leg_adl_rank({
        "exchange": "okx",
        "symbol": "BTC/USDT",
        "market_type": "spot",
    })

    assert rank == 0
