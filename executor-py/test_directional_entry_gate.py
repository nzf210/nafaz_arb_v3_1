"""Entry throttles must fail closed and stop the 2026-12-15 re-entry churn."""

import pytest

from directional_entry_gate import (
    DirectionalEntryGate, EntryGateLimits,
)

NOW_MS = 1_766_000_000_000


def _limits(**overrides):
    values = {
        "min_seconds_between_entries": 300,
        "symbol_cooldown_seconds": 1800,
        "symbol_emergency_cooldown_seconds": 14400,
        "max_entries_per_day": 8,
        "max_consecutive_emergency_exits": 3,
        "max_open_positions": 3,
    }
    values.update(overrides)
    return EntryGateLimits(**values)


class FakeStore:
    def __init__(self, **state):
        self.state = {
            "open_positions": 0,
            "entries_today": 0,
            "last_entry_ms": None,
            "last_close_ms": None,
            "last_close_reason": None,
            "consecutive_emergency_exits": 0,
        }
        self.state.update(state)
        self.calls = []

    def directional_entry_gate_state(
        self, base_asset, day_start_ms, recent_limit, closed_since_ms=0
    ):
        self.calls.append(
            (base_asset, day_start_ms, recent_limit, closed_since_ms)
        )
        return dict(self.state)


class FailingStore:
    def directional_entry_gate_state(self, *args):
        raise RuntimeError("postgres unavailable")


def _gate(store, **overrides):
    return DirectionalEntryGate(store, _limits(**overrides), clock_ms=lambda: NOW_MS)


def test_entry_is_allowed_when_every_throttle_is_clear():
    store = FakeStore(last_entry_ms=NOW_MS - 301_000, last_close_ms=NOW_MS - 1_801_000)
    decision = _gate(store).check("xau")
    assert decision.allowed is True
    assert decision.reason == "within_entry_limits"
    assert store.calls == [
        ("XAU", NOW_MS - (NOW_MS % 86_400_000), 3, NOW_MS - 14_400_000)
    ]


def test_global_entry_spacing_blocks_the_same_candle_burst():
    store = FakeStore(last_entry_ms=NOW_MS - 10_000)
    decision = _gate(store).check("BTC")
    assert decision.allowed is False
    assert decision.reason == "global_entry_rate_limited"


def test_symbol_cooldown_blocks_normal_close_reentry():
    store = FakeStore(last_close_ms=NOW_MS - 60_000, last_close_reason="4h_regime_invalidated")
    decision = _gate(store).check("LTC")
    assert decision.allowed is False
    assert decision.reason == "symbol_cooldown"


def test_emergency_close_uses_the_longer_symbol_cooldown():
    store = FakeStore(
        last_close_ms=NOW_MS - 3_600_000,
        last_close_reason="emergency_close_verified",
    )
    decision = _gate(store).check("XAU")
    assert decision.allowed is False
    assert decision.reason == "symbol_emergency_cooldown"


def test_emergency_cooldown_expires_after_four_hours():
    store = FakeStore(
        last_close_ms=NOW_MS - 14_401_000,
        last_close_reason="emergency_exit_recovery_retry",
    )
    assert _gate(store).check("XAU").allowed is True


def test_daily_entry_ceiling_blocks_further_opens():
    store = FakeStore(entries_today=8)
    decision = _gate(store).check("ETH")
    assert decision.allowed is False
    assert decision.reason == "max_entries_per_day_reached"


def test_three_consecutive_emergency_exits_halt_new_entries():
    store = FakeStore(consecutive_emergency_exits=3)
    decision = _gate(store).check("NEAR")
    assert decision.allowed is False
    assert decision.reason == "consecutive_emergency_exit_halt"


def test_open_position_ceiling_is_enforced_before_sizing():
    store = FakeStore(open_positions=3)
    decision = _gate(store).check("SOL")
    assert decision.allowed is False
    assert decision.reason == "max_open_positions_reached"


def test_gate_fails_closed_when_history_is_unavailable():
    decision = _gate(FailingStore()).check("BTC")
    assert decision.allowed is False
    assert decision.reason == "state_unavailable"


def test_gate_fails_closed_for_a_missing_base_asset():
    decision = _gate(FakeStore()).check("")
    assert decision.allowed is False
    assert decision.reason == "base_asset_missing"


def test_gate_fails_closed_when_state_is_incomplete():
    store = FakeStore()
    del store.state["consecutive_emergency_exits"]
    decision = _gate(store).check("BTC")
    assert decision.allowed is False
    assert decision.reason == "state_invalid"


def test_limits_reject_emergency_cooldown_shorter_than_normal_and_non_integers():
    with pytest.raises(ValueError, match="emergency cooldown"):
        _limits(symbol_cooldown_seconds=1800, symbol_emergency_cooldown_seconds=600)
    with pytest.raises(ValueError, match="max_entries_per_day"):
        _limits(max_entries_per_day=True)
    with pytest.raises(ValueError, match="max_open_positions"):
        _limits(max_open_positions=0)
    with pytest.raises(ValueError, match="cooldowns"):
        _limits(min_seconds_between_entries=0)
