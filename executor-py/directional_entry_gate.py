"""Fail-closed throttles that stop re-entry churn after a position closes.

Live 2026-12-15 opened 112 positions in one UTC day: 84 were emergency exits and
XAU/BTC/ETH re-entered every 7-17 minutes on the next 15M candle, with bursts of
nine entries inside a single minute. Signal gates alone cannot stop that loop,
because every new candle is a legitimately new signal. These limits are checked
immediately before sizing/execution and fail closed when their state is
unavailable.
"""

from dataclasses import dataclass
import math
import time
from typing import Any, Mapping, Optional

UTC_DAY_MS = 86_400_000
EMERGENCY_EXIT_PREFIX = "emergency"


@dataclass(frozen=True)
class EntryGateLimits:
    """Operator-reviewed entry throttles; every value must be explicit and > 0."""

    min_seconds_between_entries: float
    symbol_cooldown_seconds: float
    symbol_emergency_cooldown_seconds: float
    max_entries_per_day: int
    max_consecutive_emergency_exits: int
    max_open_positions: int

    def __post_init__(self):
        seconds = (
            self.min_seconds_between_entries,
            self.symbol_cooldown_seconds,
            self.symbol_emergency_cooldown_seconds,
        )
        if not all(math.isfinite(value) and value > 0 for value in seconds):
            raise ValueError("entry gate cooldowns must be finite and > 0")
        if self.symbol_emergency_cooldown_seconds < self.symbol_cooldown_seconds:
            raise ValueError(
                "entry gate emergency cooldown must be at least the normal cooldown"
            )
        integers = (
            ("max_entries_per_day", self.max_entries_per_day),
            ("max_consecutive_emergency_exits", self.max_consecutive_emergency_exits),
            ("max_open_positions", self.max_open_positions),
        )
        for name, value in integers:
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"entry gate {name} must be an integer >= 1")

    @classmethod
    def from_config(cls, config: Mapping[str, Any]) -> "EntryGateLimits":
        limits = (config or {}).get("entry_limits") or {}
        return cls(
            min_seconds_between_entries=float(limits["min_seconds_between_entries"]),
            symbol_cooldown_seconds=float(limits["symbol_cooldown_seconds"]),
            symbol_emergency_cooldown_seconds=float(
                limits["symbol_emergency_cooldown_seconds"]
            ),
            max_entries_per_day=int(limits["max_entries_per_day"]),
            max_consecutive_emergency_exits=int(
                limits["max_consecutive_emergency_exits"]
            ),
            max_open_positions=int(limits["max_open_positions"]),
        )


@dataclass(frozen=True)
class EntryGateDecision:
    allowed: bool
    reason: str


class DirectionalEntryGate:
    """Evaluate per-base-asset entry throttles against durable position history."""

    def __init__(
        self,
        db_store: Any,
        limits: EntryGateLimits,
        clock_ms=None,
    ):
        self.db_store = db_store
        self.limits = limits
        self.clock_ms = clock_ms or (lambda: int(time.time() * 1000))

    def check(self, base_asset: str) -> EntryGateDecision:
        base = str(base_asset or "").strip().upper()
        if not base:
            return EntryGateDecision(False, "base_asset_missing")
        now_ms = int(self.clock_ms())
        day_start_ms = now_ms - (now_ms % UTC_DAY_MS)
        emergency_window_start_ms = now_ms - int(
            self.limits.symbol_emergency_cooldown_seconds * 1000.0
        )
        try:
            state = self.db_store.directional_entry_gate_state(
                base, day_start_ms, self.limits.max_consecutive_emergency_exits,
                emergency_window_start_ms,
            )
        except Exception:
            return EntryGateDecision(False, "state_unavailable")
        try:
            open_positions = int(state["open_positions"])
            entries_today = int(state["entries_today"])
            last_entry_ms = _optional_int(state.get("last_entry_ms"))
            last_close_ms = _optional_int(state.get("last_close_ms"))
            last_close_reason = str(state.get("last_close_reason") or "")
            consecutive = int(state["consecutive_emergency_exits"])
        except (KeyError, TypeError, ValueError):
            return EntryGateDecision(False, "state_invalid")

        if open_positions >= self.limits.max_open_positions:
            return EntryGateDecision(False, "max_open_positions_reached")
        if entries_today >= self.limits.max_entries_per_day:
            return EntryGateDecision(False, "max_entries_per_day_reached")
        if (
            last_entry_ms is not None
            and now_ms - last_entry_ms
            < self.limits.min_seconds_between_entries * 1000.0
        ):
            return EntryGateDecision(False, "global_entry_rate_limited")
        if consecutive >= self.limits.max_consecutive_emergency_exits:
            return EntryGateDecision(False, "consecutive_emergency_exit_halt")
        if last_close_ms is not None:
            emergency = last_close_reason.lower().startswith(EMERGENCY_EXIT_PREFIX)
            cooldown_seconds = (
                self.limits.symbol_emergency_cooldown_seconds
                if emergency
                else self.limits.symbol_cooldown_seconds
            )
            if now_ms - last_close_ms < cooldown_seconds * 1000.0:
                return EntryGateDecision(
                    False,
                    "symbol_emergency_cooldown"
                    if emergency
                    else "symbol_cooldown",
                )
        return EntryGateDecision(True, "within_entry_limits")


def _optional_int(value: Optional[Any]) -> Optional[int]:
    if value is None:
        return None
    return int(value)
