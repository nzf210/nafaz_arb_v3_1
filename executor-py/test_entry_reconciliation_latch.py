"""Safety tests for ambiguous entry-order reconciliation outcomes."""

import json

from consumer import SignalConsumer


class MockRedis:
    def __init__(self):
        self.store = {}

    def get(self, key):
        return self.store.get(key)

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.store:
            return False
        self.store[key] = value
        return True


def test_ambiguous_entry_latches_kill_switch_and_persists_reconciliation_marker():
    redis = MockRedis()
    consumer = SignalConsumer(
        redis_client=redis,
        executor=object(),
        default_dry_run=False,
        clock_ms=lambda: 123456,
    )
    signal = {"signal_id": "sig-1", "base_asset": "BTC"}
    result = {
        "status": "ENTRY_RECONCILIATION_REQUIRED",
        "reason": "entry_order_submission_uncertain",
        "qty_filled_a": 0.25,
        "qty_filled_b": 0.0,
        "order_a": {"id": "order-a", "status": "closed"},
    }

    consumer._persist_outcome(signal, result, executed=True)

    assert redis.get("core:kill_switch") == "true"
    assert redis.get("core:kill_switch_reason") == "auto:entry_reconciliation_required"
    marker = json.loads(redis.get("core:entry_reconciliation:sig-1"))
    assert marker["signal_id"] == "sig-1"
    assert marker["base_asset"] == "BTC"
    assert marker["recorded_at_ms"] == 123456
    assert marker["result"]["qty_filled_a"] == 0.25


def test_ambiguous_entry_does_not_overwrite_manual_kill_switch_reason():
    redis = MockRedis()
    redis.set("core:kill_switch_reason", "operator:manual-halt")
    consumer = SignalConsumer(redis_client=redis, executor=object())
    signal = {"signal_id": "sig-2", "base_asset": "ETH"}

    consumer._persist_outcome(
        signal,
        {"status": "ENTRY_RECONCILIATION_REQUIRED", "qty_filled_a": 0.0},
        executed=True,
    )

    assert redis.get("core:kill_switch") == "true"
    assert redis.get("core:kill_switch_reason") == "operator:manual-halt"
    assert redis.get("core:entry_reconciliation:sig-2") is not None
