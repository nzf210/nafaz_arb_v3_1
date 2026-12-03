"""Kill switch blocks entries while watchdog exits remain callable."""

from unittest.mock import MagicMock

from consumer import SignalConsumer
from watchdog import RiskWatchdog


def test_kill_switch_rejects_new_signal_before_executor_is_called():
    redis = MagicMock()
    redis.get.return_value = "true"
    executor = MagicMock()
    consumer = SignalConsumer(
        redis_client=redis,
        executor=executor,
        clock_ms=lambda: 1_000,
    )
    signal = {
        "schema_version": "3.1",
        "signal_id": "signal-kill-switch",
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

    result = consumer.process_signal(signal)

    assert result["status"] == "REJECTED"
    assert result["reason"] == "kill_switch_active"
    executor.execute_signal.assert_not_called()


def test_active_kill_switch_does_not_suppress_watchdog_unwind_callback():
    redis = MagicMock()
    redis.get.return_value = "true"
    unwind = MagicMock(return_value={"status": "UNWOUND_VERIFIED"})
    notifier = MagicMock()
    watchdog = RiskWatchdog(
        redis_client=redis,
        unwind_callback=unwind,
        notifier=notifier,
        dry_run=False,
    )
    position = {"base_asset": "BTC"}

    watchdog._execute_unwind_and_finalize(position, "TEST_EXIT")

    unwind.assert_called_once_with(position)


def test_active_kill_switch_does_not_suppress_margin_monitoring():
    redis = MagicMock()
    redis.get.return_value = "true"
    notifier = MagicMock()
    watchdog = RiskWatchdog(redis_client=redis, notifier=notifier)

    result = watchdog.check_margin_ratios({"okx": 0.65})

    assert result == {"okx": "WARNING"}
    notifier.send.assert_called_once()
