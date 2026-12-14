from directional_entry import confirm_15m_entry
from directional_regime import DirectionalAction, MarketRegime


def test_15m_entry_confirmation_follows_4h_regime_and_breakout_direction():
    long = confirm_15m_entry(MarketRegime.BULLISH_STRONG, 101, 100, 1.5, 1.2)
    short = confirm_15m_entry(MarketRegime.BEARISH_WEAK, 99, 100, 1.4, 1.2)
    assert long.confirmed and long.action == DirectionalAction.SPOT_LONG
    assert short.confirmed and short.action == DirectionalAction.FUTURES_SHORT


def test_15m_entry_rejects_sideways_conflicts_and_low_volume():
    sideways = confirm_15m_entry(MarketRegime.SIDEWAYS, 101, 100, 2, 1)
    no_break = confirm_15m_entry(MarketRegime.BULLISH_WEAK, 99, 100, 2, 1)
    low_volume = confirm_15m_entry(MarketRegime.BEARISH_STRONG, 99, 100, 0.8, 1)
    assert not sideways.confirmed and sideways.reason == "regime_blocks_entry"
    assert not no_break.confirmed and no_break.reason == "upside_structure_break_not_confirmed"
    assert not low_volume.confirmed and low_volume.reason == "volume_confirmation_missing"


def test_15m_entry_rejects_invalid_inputs():
    result = confirm_15m_entry(MarketRegime.BULLISH_STRONG, float("nan"), 100, 1, 1)
    assert not result.confirmed and result.reason == "non_finite_input"
    invalid_threshold = confirm_15m_entry(
        MarketRegime.BULLISH_STRONG, 101, 100, 1, 0
    )
    assert not invalid_threshold.confirmed and invalid_threshold.reason == "invalid_input"


def test_structure_break_tolerance_admits_near_trigger_but_not_a_distant_price():
    strict_long = confirm_15m_entry(MarketRegime.BULLISH_WEAK, 99.5, 100, 2, 1)
    tolerant_long = confirm_15m_entry(MarketRegime.BULLISH_WEAK, 99.5, 100, 2, 1, 1.0)
    far_long = confirm_15m_entry(MarketRegime.BULLISH_WEAK, 98, 100, 2, 1, 1.0)
    strict_short = confirm_15m_entry(MarketRegime.BEARISH_WEAK, 100.5, 100, 2, 1)
    tolerant_short = confirm_15m_entry(MarketRegime.BEARISH_WEAK, 100.5, 100, 2, 1, 1.0)
    assert not strict_long.confirmed
    assert strict_long.reason == "upside_structure_break_not_confirmed"
    assert tolerant_long.confirmed and tolerant_long.action == DirectionalAction.SPOT_LONG
    assert not far_long.confirmed and far_long.reason == "upside_structure_break_not_confirmed"
    assert not strict_short.confirmed
    assert strict_short.reason == "downside_structure_break_not_confirmed"
    assert tolerant_short.confirmed and tolerant_short.action == DirectionalAction.FUTURES_SHORT


def test_structure_break_tolerance_is_bounded():
    negative = confirm_15m_entry(MarketRegime.BULLISH_STRONG, 101, 100, 1, 1, -1)
    too_wide = confirm_15m_entry(MarketRegime.BULLISH_STRONG, 101, 100, 1, 1, 5.5)
    assert not negative.confirmed and negative.reason == "invalid_input"
    assert not too_wide.confirmed and too_wide.reason == "invalid_input"
