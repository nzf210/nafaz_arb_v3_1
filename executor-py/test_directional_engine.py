from directional_engine import evaluate_directional_signal
from directional_regime import RegimeMetrics, RegimeThresholds, DirectionalAction
from directional_structure import Candle


THRESHOLDS = RegimeThresholds(15, 20, 30, 8)
CANDLES_1H = [
    Candle(100, 90, 95),
    Candle(105, 88, 98),
    Candle(120, 95, 110),
    Candle(110, 92, 100),
    Candle(108, 85, 95),
    Candle(103, 89, 97),
    Candle(102, 90, 96),
]


def _evaluate(metrics=None, **overrides):
    args = {
        "regime_metrics_4h": metrics or RegimeMetrics(110, 108, 100, 32, 2, 0.5),
        "regime_thresholds": THRESHOLDS,
        "candles_1h": CANDLES_1H,
        "close_15m": 100,
        "trigger_level_15m": 99,
        "volume_ratio_15m": 1.5,
        "minimum_volume_ratio_15m": 1.2,
        "atr_1h": 2,
        "stop_buffer_atr": 0.5,
        "structural_targets_1h": [108, 110],
        "cost_per_unit_usdt": 0.5,
        "minimum_net_reward_risk": 0.4,
    }
    args.update(overrides)
    return evaluate_directional_signal(**args)


def test_directional_engine_builds_bullish_spot_long_draft():
    result = _evaluate()
    assert result.reason == "signal_validated"
    assert result.signal is not None
    assert result.signal.action == DirectionalAction.SPOT_LONG
    assert result.signal.entry_price == 100
    assert result.signal.initial_stop == 84
    assert result.signal.targets.tp1 == 108
    assert result.signal.targets.tp2 == 110


def test_directional_engine_blocks_sideways_and_extreme_volatility():
    sideways = _evaluate(RegimeMetrics(100, 100, 100, 10, 1, 0))
    extreme = _evaluate(RegimeMetrics(110, 108, 100, 35, 9, 0.5))
    assert sideways.signal is None and sideways.reason.startswith("regime_blocks_entry")
    assert extreme.signal is None and extreme.reason.startswith("regime_blocks_entry")


def test_directional_engine_blocks_missing_entry_and_unprofitable_targets():
    no_break = _evaluate(trigger_level_15m=101)
    no_target = _evaluate(structural_targets_1h=[101], minimum_net_reward_risk=2)
    assert no_break.signal is None and no_break.reason.startswith("entry_not_confirmed")
    assert no_target.signal is None
    assert no_target.reason == "no_structure_target_meets_net_reward_risk"


def _sideways_metrics():
    # close is not stacked above both EMAs and ADX is below the sideways cap,
    # so the strict classifier returns SIDEWAYS while the EMA fast/slow bias is
    # still bullish.
    return RegimeMetrics(100, 101, 99, 10, 1, 0.1)


def test_bias_fallback_is_off_by_default():
    result = _evaluate(_sideways_metrics())
    assert result.signal is None and result.reason.startswith("regime_blocks_entry")


def test_bias_fallback_allows_sideways_entry_when_explicitly_enabled():
    result = _evaluate(_sideways_metrics(), allow_bias_without_alignment=True)
    assert result.reason == "signal_validated"
    assert result.signal is not None
    assert result.signal.action == DirectionalAction.SPOT_LONG


def test_bias_fallback_never_overrides_extreme_volatility():
    extreme = RegimeMetrics(110, 108, 100, 35, 9, 0.5)
    result = _evaluate(extreme, allow_bias_without_alignment=True)
    assert result.signal is None
    assert result.reason == "regime_blocks_entry:EXTREME_VOLATILITY"


def _overextended_thresholds(max_extension_atr):
    return RegimeThresholds(15, 20, 30, 8, max_extension_atr)


# close 200, ema50 100, atr 1% of close = 2.0 -> price is 50 ATR above the EMA.
_STRETCHED_UP = RegimeMetrics(200, 180, 100, 32, 1.0, 0.5)
# mirror image: price far below the EMA in a bearish stack.
_STRETCHED_DOWN = RegimeMetrics(100, 120, 200, 32, 1.0, -0.5)


def test_overextension_blocks_long_after_a_stretched_rally():
    result = _evaluate(_STRETCHED_UP, regime_thresholds=_overextended_thresholds(8))
    assert result.signal is None
    assert result.reason == "regime_blocks_entry:overextended"


def test_overextension_blocks_short_at_a_washed_out_low():
    result = _evaluate(_STRETCHED_DOWN, regime_thresholds=_overextended_thresholds(8))
    assert result.signal is None
    assert result.reason == "regime_blocks_entry:overextended"


def test_overextension_guard_is_off_at_zero_and_allows_normal_trends():
    stretched = _evaluate(_STRETCHED_UP)  # default thresholds: guard disabled
    assert stretched.reason == "signal_validated"
    # 110 vs ema50 100, atr 2% of close -> 4.5 ATR: inside an 8 ATR limit.
    normal = RegimeMetrics(110, 108, 100, 32, 2, 0.5)
    result = _evaluate(normal, regime_thresholds=_overextended_thresholds(8))
    assert result.reason == "signal_validated"


def test_stop_floor_widens_a_1h_stop_inside_the_4h_noise():
    # 4H ATR is 5% of close 110 = 5.5. Swing low 109.2 + 0.5 * ATR1h 2 = 108.2,
    # only 1.8 from entry: inside the 4H noise. A 1.0 ATR floor needs 5.5.
    metrics = RegimeMetrics(110, 108, 100, 32, 5.0, 0.5)
    tight_candles = [Candle(111, 109.5, 110), Candle(112, 109.8, 110),
                     Candle(110.5, 109.2, 110), Candle(111, 109.6, 110),
                     Candle(111.5, 109.9, 110), Candle(111, 110, 110)]
    kwargs = dict(close_15m=110, trigger_level_15m=109.5,
                  candles_1h=tight_candles, structural_targets_1h=[115, 120])
    tight = _evaluate(metrics, **kwargs)
    floored = _evaluate(metrics, **kwargs, stop_min_regime_atr=1.0)
    assert tight.signal is not None and floored.signal is not None
    assert tight.signal.initial_stop == 108.2
    assert floored.signal.initial_stop == 104.5


def test_stop_floor_leaves_a_stop_already_wider_than_the_floor_untouched():
    # Swing low 102 + 0.5 * 2 = 101, 9 from entry, far beyond 1.0 * 4H ATR.
    metrics = RegimeMetrics(110, 108, 100, 32, 5.0, 0.5)
    result = _evaluate(
        metrics, close_15m=110, trigger_level_15m=109.5,
        candles_1h=[Candle(111, 105, 110), Candle(112, 106, 110),
                    Candle(104, 102, 110), Candle(112, 107, 110),
                    Candle(111.5, 108, 110), Candle(111, 109, 110)],
        structural_targets_1h=[135, 140],
        stop_min_regime_atr=1.0,
    )
    assert result.signal is not None
    assert result.signal.initial_stop == 101


def test_stop_floor_fails_closed_without_a_usable_regime_atr():
    result = _evaluate(
        RegimeMetrics(110, 108, 100, 32, 0.0, 0.5),
        stop_min_regime_atr=1.0,
    )
    assert result.signal is None
    assert result.reason == "regime_atr_unavailable_for_stop_floor"
