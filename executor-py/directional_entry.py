"""15M breakout confirmation gated by the 4H directional regime."""

from dataclasses import dataclass
import math

from directional_regime import DirectionalAction, MarketRegime, action_for_regime

MAX_STRUCTURE_BREAK_TOLERANCE_PCT = 5.0


@dataclass(frozen=True)
class EntryConfirmation:
    confirmed: bool
    action: DirectionalAction
    reason: str


def confirm_15m_entry(
    regime: MarketRegime,
    close_15m: float,
    structure_trigger: float,
    volume_ratio: float,
    minimum_volume_ratio: float,
    structure_break_tolerance_pct: float = 0.0,
) -> EntryConfirmation:
    values = (
        close_15m, structure_trigger, volume_ratio, minimum_volume_ratio,
        structure_break_tolerance_pct,
    )
    if not all(math.isfinite(value) for value in values):
        return EntryConfirmation(False, DirectionalAction.NO_ENTRY, "non_finite_input")
    if (
        close_15m <= 0 or structure_trigger <= 0 or volume_ratio < 0
        or minimum_volume_ratio <= 0
        or not 0 <= structure_break_tolerance_pct <= MAX_STRUCTURE_BREAK_TOLERANCE_PCT
    ):
        return EntryConfirmation(False, DirectionalAction.NO_ENTRY, "invalid_input")

    action = action_for_regime(regime)
    if action == DirectionalAction.NO_ENTRY:
        return EntryConfirmation(False, action, "regime_blocks_entry")
    if volume_ratio < minimum_volume_ratio:
        return EntryConfirmation(False, action, "volume_confirmation_missing")
    # A 0% tolerance keeps the strict "close must clear the confirmed swing"
    # rule. A positive tolerance allows an entry when price is within that
    # percentage of the trigger on the correct side, which is what makes the
    # confirmed (lagging) swing usable in practice; it is bounded so it can
    # never turn into an unconfirmed chase.
    tolerance = structure_break_tolerance_pct / 100.0
    if action == DirectionalAction.SPOT_LONG and close_15m <= structure_trigger * (1.0 - tolerance):
        return EntryConfirmation(False, action, "upside_structure_break_not_confirmed")
    if action == DirectionalAction.FUTURES_SHORT and close_15m >= structure_trigger * (1.0 + tolerance):
        return EntryConfirmation(False, action, "downside_structure_break_not_confirmed")
    return EntryConfirmation(True, action, "confirmed")
