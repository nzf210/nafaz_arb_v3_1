"""Unit tests for deterministic Directional Trading v1 core math."""

import pytest

from directional_regime import (
    DirectionalAction, MarketRegime, RegimeMetrics, RegimeThresholds,
    action_for_regime, classify_market_regime,
)
from directional_structure import Candle, find_confirmed_swings
from directional_stops import calculate_initial_stop, tighten_trailing_stop
from directional_targets import select_structure_targets
from directional_risk import calculate_risk_budget, remaining_shared_risk_budget
from directional_position_sizer import (
    DIRECTIONAL_ALLOCATION_CAP_USDT, remaining_directional_allocation,
    size_directional_position,
)
from directional_lifecycle import PositionState, transition_position


THRESHOLDS = RegimeThresholds(
    adx_sideways_max=15, adx_weak_min=20, adx_strong_min=30,
    atr_pct_extreme_min=8,
)


def test_regime_classification_and_action_mapping():
    bullish = RegimeMetrics(110, 108, 100, 32, 2, 0.5)
    bearish = RegimeMetrics(90, 92, 100, 32, 2, -0.5)
    sideways = RegimeMetrics(100, 100, 100, 10, 1, 0)
    extreme = RegimeMetrics(110, 108, 100, 35, 9, 0.5)
    assert classify_market_regime(bullish, THRESHOLDS) == MarketRegime.BULLISH_STRONG
    assert action_for_regime(MarketRegime.BULLISH_WEAK) == DirectionalAction.SPOT_LONG
    assert classify_market_regime(bearish, THRESHOLDS) == MarketRegime.BEARISH_STRONG
    assert action_for_regime(MarketRegime.BEARISH_WEAK) == DirectionalAction.FUTURES_SHORT
    assert classify_market_regime(sideways, THRESHOLDS) == MarketRegime.SIDEWAYS
    assert action_for_regime(MarketRegime.SIDEWAYS) == DirectionalAction.NO_ENTRY
    assert classify_market_regime(extreme, THRESHOLDS) == MarketRegime.EXTREME_VOLATILITY


def test_regime_fails_closed_on_conflicting_or_invalid_metrics():
    conflict = RegimeMetrics(100, 102, 98, 25, 2, -0.1)
    invalid = RegimeMetrics(float("nan"), 102, 98, 25, 2, 0.1)
    assert classify_market_regime(conflict, THRESHOLDS) == MarketRegime.UNCERTAIN
    assert classify_market_regime(invalid, THRESHOLDS) == MarketRegime.UNCERTAIN


def test_extension_guard_limits_atr_distance():
    from directional_regime import is_overextended
    # close 110, ema50 100, atr 2% of close = 2.2 -> 4.5 ATR above.
    metrics = RegimeMetrics(110, 108, 100, 32, 2, 0.5)
    assert not is_overextended(metrics, DirectionalAction.SPOT_LONG, 0)   # disabled
    assert not is_overextended(metrics, DirectionalAction.SPOT_LONG, 5)
    assert is_overextended(metrics, DirectionalAction.SPOT_LONG, 4)
    # The opposite side at a price above the EMA is not stretched downward.
    assert not is_overextended(metrics, action_for_regime(MarketRegime.BEARISH_WEAK), 4)
    # Fail closed on unusable metrics even at the smallest limit.
    assert is_overextended(RegimeMetrics(110, 108, 100, 32, 0, 0.5),
                           DirectionalAction.SPOT_LONG, 1)
    assert not is_overextended(metrics, DirectionalAction.NO_ENTRY, 1)


def test_confirmed_swing_structure_and_validation():
    candles = [
        Candle(10, 8, 9), Candle(11, 7, 9), Candle(15, 9, 12),
        Candle(12, 8, 10), Candle(11, 6, 9), Candle(10, 7, 8),
    ]
    levels = find_confirmed_swings(candles, left_bars=1, right_bars=1)
    assert levels.swing_high == 15
    assert levels.swing_low == 6
    # Anchored to a reference price, the levels must bracket that price: the
    # nearest swing low below it and the nearest swing high above it. Picking
    # the newest swing instead can place a LONG stop above entry.
    anchored = find_confirmed_swings(candles, left_bars=1, right_bars=1, reference_price=10.5)
    assert anchored.swing_low == 7
    assert anchored.swing_high == 15

    with pytest.raises(ValueError):
        find_confirmed_swings(candles, left_bars=1, right_bars=1, reference_price=0)
    with pytest.raises(ValueError):
        find_confirmed_swings(candles, left_bars=0, right_bars=1)


def test_dynamic_stop_and_trailing_never_widen():
    long_stop = calculate_initial_stop("LONG", 100, swing_low=95, swing_high=None, atr_1h=2, buffer_atr=0.5)
    short_stop = calculate_initial_stop("SHORT", 100, swing_low=None, swing_high=105, atr_1h=2, buffer_atr=0.5)
    assert long_stop == 94
    assert short_stop == 106
    assert tighten_trailing_stop("LONG", 94, 92) == 94
    assert tighten_trailing_stop("LONG", 94, 96) == 96
    assert tighten_trailing_stop("SHORT", 106, 108) == 106
    assert tighten_trailing_stop("SHORT", 106, 104) == 104


def test_structure_targets_filter_costs_and_rank_nearest_valid_target():
    plan = select_structure_targets(
        "LONG", entry_price=100, stop_price=95,
        structural_targets=[102, 110, 108], cost_per_unit=0.5,
        min_net_reward_risk=1.0,
    )
    assert plan is not None
    assert plan.tp1 == 108
    assert plan.tp2 == 110
    assert plan.tp1_net_rr == pytest.approx((8 - 0.5) / 5.5)
    short_plan = select_structure_targets(
        "SHORT", 100, 105, [99, 95], 0.5, 0.5
    )
    assert short_plan is not None and short_plan.tp1 == 95
    assert select_structure_targets("LONG", 100, 95, [101], 2.0, 1.0) is None


def test_hybrid_risk_budget_and_parent_child_shared_budget():
    budget = calculate_risk_budget(
        directional_equity_usdt=50, risk_pct=0.02,
        max_trade_risk_usdt=2, daily_remaining_usdt=0.8,
        portfolio_remaining_usdt=1.5,
    )
    assert budget.trade_risk_usdt == pytest.approx(0.8)
    assert remaining_shared_risk_budget(1.0, [0.3, 0.2]) == pytest.approx(0.5)
    assert remaining_shared_risk_budget(1.0, [0.6, 0.5]) == 0


def test_directional_sizing_respects_combined_allocation_and_minimums():
    assert DIRECTIONAL_ALLOCATION_CAP_USDT == 50
    remaining = remaining_directional_allocation(30)
    assert remaining == 20
    size = size_directional_position(
        entry_price=100, stop_price=95, risk_budget_usdt=1,
        cost_per_unit_usdt=0.2, contract_multiplier=1,
        quantity_step=0.01, minimum_quantity=0.01,
        minimum_notional_usdt=5, remaining_allocation_usdt=remaining,
    )
    assert size.notional_usdt <= 20
    assert size.estimated_risk_usdt <= 1
    with pytest.raises(ValueError):
        size_directional_position(
            entry_price=100, stop_price=99.99, risk_budget_usdt=0.01,
            cost_per_unit_usdt=0, contract_multiplier=1,
            quantity_step=0.1, minimum_quantity=0.1,
            minimum_notional_usdt=25, remaining_allocation_usdt=20,
        )


def test_directional_lifecycle_rejects_unprotected_open_state():
    state = transition_position(PositionState.SCANNING, PositionState.SIGNAL_VALIDATED)
    state = transition_position(state, PositionState.RISK_APPROVED)
    state = transition_position(state, PositionState.ENTRY_PENDING)
    state = transition_position(state, PositionState.POSITION_OPEN)
    with pytest.raises(ValueError):
        transition_position(state, PositionState.PROTECTED)
    state = transition_position(state, PositionState.PROTECTION_PENDING)
    state = transition_position(state, PositionState.PROTECTED)
    with pytest.raises(ValueError):
        transition_position(state, PositionState.CLOSED)
    state = transition_position(state, PositionState.EXIT_PENDING)
    state = transition_position(state, PositionState.CLOSED)
    assert state == PositionState.CLOSED
