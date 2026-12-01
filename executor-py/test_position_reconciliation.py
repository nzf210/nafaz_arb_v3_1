"""Tests for accurate CEX position drift reconciliation."""

from watchdog import RiskWatchdog, TelegramNotifier
from reconcile import ReconcileMixin
from types import SimpleNamespace
from telegram_formatters import format_risk_status


class Redis:
    def __init__(self):
        self.values = {}

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value, **kwargs):
        self.values[key] = value
        return True


class PositionExchange:
    def __init__(self, positions=None, balance=None, error=None):
        self.positions = positions
        self.balance = balance or {"total": {}}
        self.error = error

    def fetch_positions(self, symbols):
        if self.error:
            raise RuntimeError(self.error)
        return self.positions

    def fetch_balance(self):
        return self.balance


def _position():
    return {
        "base_asset": "BTC",
        "qty": 0.02,
        "leg_a": {"exchange": "okx", "symbol": "BTC/USDT:USDT"},
        "leg_b": {"exchange": "mexc", "symbol": "BTC/USDT:USDT"},
    }


def test_perpetual_drift_does_not_fall_back_to_spot_wallet_balance():
    okx = PositionExchange(positions=[], balance={"total": {"BTC": 0.02}})
    mexc = PositionExchange(positions=[{"symbol": "BTC/USDT:USDT", "contracts": 0.02}])
    watchdog = RiskWatchdog(
        Redis(),
        exchanges={"okx": okx, "mexc": mexc},
        notifier=TelegramNotifier(dry_run=True),
    )

    result = watchdog.reconcile_positions([_position()])
    watchdog.reconcile_positions([_position()])

    assert result["status"] == "DRIFT_DETECTED"
    assert result["drifts"][0]["actual_qty_a"] == 0
    assert result["drifts"][0]["leg_a_exchange"] == "okx"
    assert sum("[DRIFT]" in message for message in watchdog.notifier.outbox) == 1


def test_position_api_failure_is_reported_as_unavailable_not_as_zero_drift():
    okx = PositionExchange(error="private endpoint timeout")
    mexc = PositionExchange(positions=[{"symbol": "BTC/USDT:USDT", "contracts": 0.02}])
    notifier = TelegramNotifier(dry_run=True)
    watchdog = RiskWatchdog(
        Redis(),
        exchanges={"okx": okx, "mexc": mexc},
        notifier=notifier,
    )

    result = watchdog.reconcile_positions([_position()])
    watchdog.reconcile_positions([_position()])

    assert result["status"] == "DATA_UNAVAILABLE"
    assert result["drifts"] == []
    assert result["unavailable"][0]["issues"][0]["exchange"] == "okx"
    assert any("okx" in message and "DRIFT DATA UNAVAILABLE" in message for message in notifier.outbox)
    assert sum("DRIFT DATA UNAVAILABLE" in message for message in notifier.outbox) == 1
    dashboard = format_risk_status(result)
    assert "Drift tidak dapat diverifikasi" in dashboard
    assert "okx" in dashboard



def test_empty_redis_positions_cache_falls_back_to_database_positions():
    expected = [{"base_asset": "ETH", "qty": 0.5}]

    class EmptyRedis:
        def get(self, key):
            return "[]"

    class ActivePositionStore:
        def load_active_positions(self):
            return expected

    host = SimpleNamespace(redis=EmptyRedis(), db_store=ActivePositionStore())

    assert ReconcileMixin._load_positions(host) == expected


def test_position_drift_activates_auto_kill_switch_and_clears_after_recovery():
    redis = Redis()
    okx = PositionExchange(positions=[])
    mexc = PositionExchange(positions=[{"symbol": "BTC/USDT:USDT", "contracts": 0.02}])
    watchdog = RiskWatchdog(
        redis,
        exchanges={"okx": okx, "mexc": mexc},
        notifier=TelegramNotifier(dry_run=True),
    )

    drift = watchdog.reconcile_positions([_position()])
    assert drift["status"] == "DRIFT_DETECTED"
    assert redis.get("core:kill_switch") == "true"
    assert redis.get("core:kill_switch_reason") == "auto:position_reconciliation_drift"

    okx.positions = [{"symbol": "BTC/USDT:USDT", "contracts": 0.02}]
    recovered = watchdog.reconcile_positions([_position()])
    assert recovered["status"] == "OK"
    assert redis.get("core:kill_switch") == "false"
    assert redis.get("core:kill_switch_reason") == ""



def test_nonempty_redis_cache_does_not_hide_database_positions():
    redis = Redis()
    redis.values["core:positions"] = '[{"base_asset":"BTC","qty":0.01}]'
    db_positions = [
        {"base_asset": "BTC", "qty": 0.01},
        {"base_asset": "ETH", "qty": 0.02},
    ]
    host = SimpleNamespace(
        redis=redis,
        db_store=SimpleNamespace(load_active_positions=lambda: db_positions),
    )

    positions = ReconcileMixin._load_positions(host)
    assert {p["base_asset"] for p in positions} == {"BTC", "ETH"}
    assert len(positions) == 2


def test_emergency_position_is_flattened_not_leg_repaired():
    class EmergencyHost(ReconcileMixin):
        def __init__(self):
            self.dry_run = False
            self.unwind_callback_calls = []
            self.unwind_callback = self._unwind
            self.notifier = type("N", (), {"send": lambda self, message: None})()
            self.exchanges = {}
            self._position_alerts = {}
            self.kill_switch_reasons = []

        def activate_kill_switch(self, reason, auto=True):
            self.kill_switch_reasons.append(reason)

        def _unwind(self, position):
            self.unwind_callback_calls.append(position)
            return {"status": "UNWOUND_VERIFIED", "verified_flat": True}

        def _finalize_position(self, position, result, close_reason):
            self.finalized = close_reason
            return True

    host = EmergencyHost()
    position = {
        "base_asset": "BTC", "qty": 0.02, "status": "EMERGENCY",
        "leg_a": {"qty": 0.01}, "leg_b": {"qty": 0.02},
    }
    drift, unavailable, repaired = host._reconcile_position(position)
    assert drift is None and unavailable is None
    assert repaired["action"] == "emergency_flatten"
    assert host.finalized == "emergency_unwind_recovery"
    assert len(host.unwind_callback_calls) == 1


def test_emergency_position_remains_drifted_if_flatten_is_not_verified():
    class EmergencyHost(ReconcileMixin):
        def __init__(self):
            self.dry_run = False
            self.unwind_callback = lambda position: {"status": "UNWIND_FAILED", "verified_flat": False}
            self.kill_switch_reasons = []

        def activate_kill_switch(self, reason, auto=True):
            self.kill_switch_reasons.append(reason)

    host = EmergencyHost()
    position = {"base_asset": "BTC", "qty": 0.02, "status": "EMERGENCY"}
    drift, unavailable, repaired = host._reconcile_position(position)
    assert drift["reason"] == "emergency_flatten_unverified"
    assert unavailable is None and repaired is None
