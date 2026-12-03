"""Fail-closed pre-entry behavior under Redis and PostgreSQL outages."""

from unittest.mock import MagicMock

import pytest

from consumer import SignalConsumer


def _valid_signal():
    return {
        "schema_version": "3.1",
        "signal_id": "fault-injection-signal",
        "profile_id": "funding_carry_core",
        "route_type": "arbitrage",
        "base_asset": "BTC",
        "target_notional_usdt": 100.0,
        "expires_at_ms": 2_000,
        "legs": {
            "leg_a": {
                "exchange": "okx", "raw_symbol": "BTC/USDT",
                "action": "BUY", "vwap_price": 100.0, "market_type": "spot",
            },
            "leg_b": {
                "exchange": "okx", "raw_symbol": "BTC/USDT",
                "action": "SELL", "vwap_price": 100.0, "market_type": "spot",
            },
        },
    }


def test_redis_kill_switch_read_outage_fails_closed_before_entry():
    redis = MagicMock()
    redis.get.side_effect = ConnectionError("redis unavailable")
    executor = MagicMock()
    consumer = SignalConsumer(
        redis_client=redis, executor=executor, clock_ms=lambda: 1_000
    )

    with pytest.raises(ConnectionError, match="redis unavailable"):
        consumer.process_signal(_valid_signal())

    executor.execute_signal.assert_not_called()


def test_redis_asset_lock_outage_fails_closed_before_entry():
    redis = MagicMock()
    redis.get.return_value = None
    redis.set.side_effect = ConnectionError("redis lock unavailable")
    executor = MagicMock()
    consumer = SignalConsumer(
        redis_client=redis, executor=executor, clock_ms=lambda: 1_000
    )

    with pytest.raises(ConnectionError, match="redis lock unavailable"):
        consumer.process_signal(_valid_signal())

    executor.execute_signal.assert_not_called()


def test_postgres_signal_claim_outage_fails_closed_before_entry():
    redis = MagicMock()
    redis.get.return_value = None
    redis.set.return_value = True
    db_store = MagicMock()
    db_store.load_profile_settings.return_value = {}
    db_store.get_active_positions_count.return_value = 0
    db_store.has_open_position.return_value = False
    db_store.claim_signal.side_effect = ConnectionError("postgres unavailable")
    executor = MagicMock()
    consumer = SignalConsumer(
        redis_client=redis,
        executor=executor,
        db_store=db_store,
        clock_ms=lambda: 1_000,
    )

    with pytest.raises(ConnectionError, match="postgres unavailable"):
        consumer.process_signal(_valid_signal())

    executor.execute_signal.assert_not_called()
    redis.delete.assert_called_once()
