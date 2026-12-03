"""
Comprehensive tests for:
1. UTC funding settlement schedule boundaries (count_expected_settlements)
2. get_real_leg_funding confirmed_zero vs missing_history
3. Actual close timestamp handling during late finalization
4. Adaptive net-edge execution guard (fail-closed and dynamic cost threshold)
5. DB persistence and idempotency
"""

import pytest
import time
from unittest.mock import MagicMock
from execution import DeltaNeutralExecutor
from watchdog import RiskWatchdog
from pnl import (
    count_expected_settlements,
    get_real_leg_funding,
    calculate_position_funding,
    estimate_net_exit_pnl,
    get_taker_fee_rate,
    is_spot_leg,
    _clear_funding_cache,
)


@pytest.fixture(autouse=True)
def reset_funding_cache():
    _clear_funding_cache()



def test_unwind_route_records_actual_fill_timestamp_and_source():
    """
    unwind_route() must prioritize lastTradeTimestamp over order placement timestamp,
    and tag close_time_source as 'actual_fill' when available, or 'estimated' when timestamps are missing.
    """
    executor = DeltaNeutralExecutor()
    executor.notifier = None
    pos = {
        "base_asset": "ETH",
        "qty": 1.0,
        "leg_a": {"exchange": "okx", "symbol": "ETH/USDT", "direction": 1},
        "leg_b": {"exchange": "mexc", "symbol": "ETH/USDT:USDT", "direction": -1},
    }

    # Case 1: Orders have lastTradeTimestamp (actual fill) differing from order placement timestamp
    order_a_fill = {"id": "a1", "timestamp": 100_000, "lastTradeTimestamp": 100_500, "price": 2000.0}
    order_b_fill = {"id": "b1", "timestamp": 100_050, "lastTradeTimestamp": 100_650, "price": 2005.0}
    executor._safe_close_leg = MagicMock(side_effect=[
        (order_a_fill, True, "ok", 1.0),
        (order_b_fill, True, "ok", 1.0),
    ])

    res = executor.unwind_route(pos, dry_run=False)
    assert res["status"] == "UNWOUND_VERIFIED"
    # unwound_at_ms should be the latest actual fill timestamp (100_650), NOT order creation timestamp (100_050)
    assert res["unwound_at_ms"] == 100_650
    assert res["closed_at_ms"] == 100_650
    assert res["close_time_source"] == "actual_fill"

    # Case 2: Only ONE leg has lastTradeTimestamp (other has order timestamp only)
    order_a_fill1 = {"id": "a2", "timestamp": 101_000, "lastTradeTimestamp": 101_500, "price": 2000.0}
    order_b_ts1 = {"id": "b2", "timestamp": 101_050, "price": 2005.0}  # No lastTradeTimestamp
    executor._safe_close_leg = MagicMock(side_effect=[
        (order_a_fill1, True, "ok", 1.0),
        (order_b_ts1, True, "ok", 1.0),
    ])
    res_partial_fill = executor.unwind_route(pos, dry_run=False)
    # Only 1 leg has verified fill timestamp -> entire position flat time is estimated!
    assert res_partial_fill["close_time_source"] == "estimated"

    # Case 3: Orders only have placement timestamp (no lastTradeTimestamp)
    order_a_ts = {"id": "a3", "timestamp": 102_000, "price": 2000.0}
    order_b_ts = {"id": "b3", "timestamp": 102_500, "price": 2005.0}
    executor._safe_close_leg = MagicMock(side_effect=[
        (order_a_ts, True, "ok", 1.0),
        (order_b_ts, True, "ok", 1.0),
    ])

    res2 = executor.unwind_route(pos, dry_run=False)
    assert res2["unwound_at_ms"] == 102_500
    # Order placement timestamp is NOT actual fill -> must be marked estimated!
    assert res2["close_time_source"] == "estimated"

    # Case 4: Orders have no timestamp at all (or None)
    before_ms = int(time.time() * 1000)
    executor._safe_close_leg = MagicMock(side_effect=[
        ({"id": "a4"}, True, "ok", 1.0),
        ({"id": "b4"}, True, "ok", 1.0),
    ])
    res3 = executor.unwind_route(pos, dry_run=False)
    after_ms = int(time.time() * 1000)
    assert before_ms <= res3["unwound_at_ms"] <= after_ms
    assert res3["close_time_source"] == "estimated"


def test_unwind_route_rejects_infinite_timestamps():
    """
    unwind_route must reject float('inf') or float('nan') timestamps via _is_valid_timestamp_ms,
    falling back safely without OverflowError or ValueError, and tagging close_time_source as 'estimated'.
    """
    executor = DeltaNeutralExecutor()
    executor.notifier = None
    pos = {
        "base_asset": "ETH",
        "qty": 1.0,
        "leg_a": {"exchange": "okx", "symbol": "ETH/USDT", "direction": 1},
        "leg_b": {"exchange": "mexc", "symbol": "ETH/USDT:USDT", "direction": -1},
    }

    # order_a returns infinity for lastTradeTimestamp
    order_a_inf = {"id": "a_inf", "timestamp": 100_000, "lastTradeTimestamp": float("inf"), "price": 2000.0}
    order_b_valid = {"id": "b_val", "timestamp": 100_050, "lastTradeTimestamp": 100_650, "price": 2005.0}
    executor._safe_close_leg = MagicMock(side_effect=[
        (order_a_inf, True, "ok", 1.0),
        (order_b_valid, True, "ok", 1.0),
    ])

    res = executor.unwind_route(pos, dry_run=False)
    assert res["status"] == "UNWOUND_VERIFIED"
    assert res["close_time_source"] == "estimated"
    # Should use the valid timestamps (100_650) without crashing on float('inf')
    assert res["unwound_at_ms"] == 100_650

    # Also test NaN timestamp on both legs
    order_a_nan = {"id": "a_nan", "timestamp": float("nan"), "lastTradeTimestamp": float("nan")}
    order_b_nan = {"id": "b_nan", "timestamp": float("nan"), "lastTradeTimestamp": float("nan")}
    executor._safe_close_leg = MagicMock(side_effect=[
        (order_a_nan, True, "ok", 1.0),
        (order_b_nan, True, "ok", 1.0),
    ])
    before_ms = int(time.time() * 1000)
    res_nan = executor.unwind_route(pos, dry_run=False)
    after_ms = int(time.time() * 1000)
    assert before_ms <= res_nan["unwound_at_ms"] <= after_ms
    assert res_nan["close_time_source"] == "estimated"


def test_unwind_route_handles_string_timestamps_without_type_error():
    """
    If an exchange returns timestamp as a numeric string (e.g. "100500"),
    _normalize_timestamp_ms must convert it to integer milliseconds so that
    max() across legs does NOT raise TypeError: '>' not supported between instances of 'int' and 'str'.
    """
    executor = DeltaNeutralExecutor()
    executor.notifier = None
    pos = {
        "base_asset": "ETH",
        "qty": 1.0,
        "leg_a": {"exchange": "okx", "symbol": "ETH/USDT", "direction": 1},
        "leg_b": {"exchange": "mexc", "symbol": "ETH/USDT:USDT", "direction": -1},
    }

    # Case 1: String lastTradeTimestamp on leg A, int on leg B
    order_a_str = {"id": "a_str", "timestamp": "100000", "lastTradeTimestamp": "100500", "price": 2000.0}
    order_b_int = {"id": "b_int", "timestamp": 100050, "lastTradeTimestamp": 100650, "price": 2005.0}
    executor._safe_close_leg = MagicMock(side_effect=[
        (order_a_str, True, "ok", 1.0),
        (order_b_int, True, "ok", 1.0),
    ])

    res = executor.unwind_route(pos, dry_run=False)
    assert res["status"] == "UNWOUND_VERIFIED"
    assert res["close_time_source"] == "actual_fill"
    assert res["unwound_at_ms"] == 100650
    assert isinstance(res["unwound_at_ms"], int)

    # Case 2: String fallback timestamp on leg A, int fallback on leg B (no lastTradeTimestamp)
    order_a_ts_str = {"id": "a_ts", "timestamp": "102000", "price": 2000.0}
    order_b_ts_int = {"id": "b_ts", "timestamp": 102500, "price": 2005.0}
    executor._safe_close_leg = MagicMock(side_effect=[
        (order_a_ts_str, True, "ok", 1.0),
        (order_b_ts_int, True, "ok", 1.0),
    ])

    res2 = executor.unwind_route(pos, dry_run=False)
    assert res2["status"] == "UNWOUND_VERIFIED"
    assert res2["close_time_source"] == "estimated"
    assert res2["unwound_at_ms"] == 102500
    assert isinstance(res2["unwound_at_ms"], int)


# --- 7. DB persistence and idempotency integration test ---

