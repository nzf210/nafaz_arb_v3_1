import pytest

from directional_exit_policy import ExitAction, evaluate_directional_exit
from directional_regime import MarketRegime


def _evaluate(**overrides):
    args = {
        "side": "LONG",
        "current_price": 105,
        "quantity": 1,
        "current_stop": 90,
        "tp1_price": 108,
        "tp2_price": 115,
        "tp1_hit": False,
        "trailing_active": False,
        "regime": MarketRegime.BULLISH_STRONG,
        "atr_1h": 2,
        "swing_low_1h": 100,
        "swing_high_1h": 110,
        "stop_buffer_atr": 0.5,
        "quantity_step": 0.01,
        "minimum_quantity": 0.01,
        "tp1_fraction": 0.5,
    }
    args.update(overrides)
    return evaluate_directional_exit(**args)


def test_exit_policy_prioritizes_stop_and_thesis_invalidation():
    stop = _evaluate(current_price=89)
    invalid = _evaluate(regime=MarketRegime.BEARISH_STRONG)
    assert stop.action == ExitAction.CLOSE_STOP
    assert invalid.action == ExitAction.CLOSE_THESIS_INVALID


def test_exit_policy_partial_tp1_and_exchange_minimum_fallback():
    partial = _evaluate(current_price=109)
    too_small = _evaluate(current_price=109, quantity=0.01, minimum_quantity=0.01)
    no_fraction = _evaluate(current_price=109, tp1_fraction=None)
    assert partial.action == ExitAction.PARTIAL_TP1
    assert partial.quantity == pytest.approx(0.5)
    assert too_small.action == ExitAction.ACTIVATE_TRAILING
    assert no_fraction.action == ExitAction.ACTIVATE_TRAILING


def test_exit_policy_closes_at_tp2_and_tightens_long_trailing_only_upward():
    tp2 = _evaluate(current_price=116, tp1_hit=True)
    trailing = _evaluate(
        current_price=109, tp1_hit=True, current_stop=99,
        swing_low_1h=104,
    )
    assert tp2.action == ExitAction.CLOSE_TP2
    assert trailing.action == ExitAction.UPDATE_TRAILING_STOP
    assert trailing.new_stop == pytest.approx(103)


def test_exit_policy_short_stop_tp_and_trailing_are_directional():
    stop = _evaluate(
        side="SHORT", current_price=111, current_stop=110,
        tp1_price=95, tp2_price=90, regime=MarketRegime.BEARISH_STRONG,
    )
    tp1 = _evaluate(
        side="SHORT", current_price=94, current_stop=110,
        tp1_price=95, tp2_price=90, regime=MarketRegime.BEARISH_STRONG,
    )
    trailing = _evaluate(
        side="SHORT", current_price=94, current_stop=105,
        tp1_price=95, tp2_price=90, tp1_hit=True,
        regime=MarketRegime.BEARISH_STRONG, swing_high_1h=100,
    )
    assert stop.action == ExitAction.CLOSE_STOP
    assert tp1.action == ExitAction.PARTIAL_TP1
    assert trailing.action == ExitAction.UPDATE_TRAILING_STOP
    assert trailing.new_stop == pytest.approx(101)


def test_exit_policy_rejects_invalid_partial_configuration():
    with pytest.raises(ValueError):
        _evaluate(tp1_fraction=1.0)


def test_exit_policy_ignores_sideways_and_uncertain_noise_for_long_and_short():
    for regime in (MarketRegime.SIDEWAYS, MarketRegime.UNCERTAIN):
        long_decision = _evaluate(regime=regime)
        short_decision = _evaluate(
            side="SHORT", current_price=95, current_stop=110,
            tp1_price=95, tp2_price=90, regime=regime,
        )
        assert long_decision.action != ExitAction.CLOSE_THESIS_INVALID
        assert long_decision.action == ExitAction.NONE
        assert short_decision.action != ExitAction.CLOSE_THESIS_INVALID


def test_profit_lock_stop_moves_stop_beyond_breakeven_for_long_and_short():
    from directional_stops import profit_lock_stop

    # LONG entry 100 -> TP1 108: 25% lock = 102 (never worse than old stop).
    assert profit_lock_stop("LONG", 100, 108, 90) == pytest.approx(102)
    assert profit_lock_stop("LONG", 100, 108, 104) == pytest.approx(104)
    # SHORT entry 100 -> TP1 92: 25% lock = 98 (min tightens).
    assert profit_lock_stop("SHORT", 100, 92, 110) == pytest.approx(98)
    assert profit_lock_stop("SHORT", 100, 92, 96) == pytest.approx(96)
    # Invalid references leave the existing stop untouched.
    assert profit_lock_stop("LONG", 0, 108, 90) == 90


def test_exit_policy_does_not_request_trailing_update_without_real_tightening():
    decision = _evaluate(
        current_price=109, tp1_hit=True, trailing_active=True,
        current_stop=103, swing_low_1h=104,
    )
    assert decision.action == ExitAction.NONE
