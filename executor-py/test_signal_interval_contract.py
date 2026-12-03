"""Regression tests for explicit funding interval requirements at the signal boundary."""

import pytest

from consumer import validate_signal_schema


def _signal(interval_a=8, interval_b=4):
    return {
        "schema_version": "3.1",
        "signal_id": "sig-test",
        "profile_id": "funding_carry_core",
        "route_type": "perp_perp_cross_cex",
        "base_asset": "BTC",
        "target_notional_usdt": 1000.0,
        "expires_at_ms": 1700000002623,
        "legs": {
            "leg_a": {
                "exchange": "okx",
                "raw_symbol": "BTC-USDT-SWAP",
                "action": "BUY_LONG",
                "vwap_price": 65000.0,
                "interval_hours": interval_a,
            },
            "leg_b": {
                "exchange": "mexc",
                "raw_symbol": "BTC_USDT",
                "action": "SELL_SHORT",
                "vwap_price": 65010.0,
                "interval_hours": interval_b,
            },
        },
    }


def test_signal_schema_accepts_explicit_positive_intervals():
    validate_signal_schema(_signal())


@pytest.mark.parametrize("interval", [None, 0, -1, 1.5, "8", "invalid", True])
def test_signal_schema_rejects_missing_or_invalid_funding_interval(interval):
    with pytest.raises(ValueError, match="interval_hours"):
        validate_signal_schema(_signal(interval_a=interval))


def test_signal_schema_rejects_missing_interval_field():
    signal = _signal()
    del signal["legs"]["leg_b"]["interval_hours"]

    with pytest.raises(ValueError, match="interval_hours"):
        validate_signal_schema(signal)


def test_signal_schema_allows_spot_leg_without_funding_interval():
    signal = _signal()
    signal["legs"]["leg_a"]["market_type"] = "spot"
    del signal["legs"]["leg_a"]["interval_hours"]

    validate_signal_schema(signal)
