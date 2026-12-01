import pytest

from directional_execution_5m import (
    ExecutionUrgencyConfig, calculate_5m_execution_urgency,
)


CONFIG = ExecutionUrgencyConfig(
    volume_lookback=3,
    body_threshold_pct=0.5,
    volume_ratio_threshold=1.5,
    max_chase_pct=1.0,
)


def _candles(last_open, last_close, last_volume=300):
    rows = []
    for index in range(5):
        open_price = 100 + index * 0.1
        close_price = open_price + 0.1
        rows.append((index, open_price, max(open_price, close_price) + 0.1,
                     min(open_price, close_price) - 0.1, close_price, 100))
    rows[-1] = (4, last_open, max(last_open, last_close) + 0.1,
                min(last_open, last_close) - 0.1, last_close, last_volume)
    return rows


def test_5m_aligned_momentum_increases_execution_urgency_only():
    result = calculate_5m_execution_urgency(_candles(100, 100.8), "BUY", 100, CONFIG)
    assert result.accepted
    assert result.urgency > 0
    assert result.reason == "aligned_5m_execution_momentum"


def test_5m_opposing_candle_prefers_passive_execution_without_reversing_signal():
    result = calculate_5m_execution_urgency(_candles(100.8, 100), "BUY", 100, CONFIG)
    assert result.accepted
    assert result.urgency == 0
    assert result.reason == "opposing_or_flat_5m_candle_passive_only"


def test_5m_chase_distance_and_bad_configuration_fail_closed():
    result = calculate_5m_execution_urgency(_candles(102, 102.2), "BUY", 100, CONFIG)
    assert not result.accepted
    assert result.reason == "max_chase_distance_exceeded"
    with pytest.raises(ValueError):
        calculate_5m_execution_urgency(_candles(100, 100.2), "BUY", 100, ExecutionUrgencyConfig(0, 0.5, 1, 1))
