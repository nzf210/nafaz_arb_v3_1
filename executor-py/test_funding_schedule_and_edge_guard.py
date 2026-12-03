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


# --- 1. count_expected_settlements unit tests ---

def test_count_expected_settlements_2min_crossing_8h_boundary():
    # 08:00:00 UTC = 8 * 3600 * 1000 = 28,800,000 ms.
    # Opened at 07:59:00 UTC (28,740,000 ms), closed at 08:01:00 UTC (28,860,000 ms).
    # Holding duration is only 2 minutes (120,000 ms), but crosses 08:00 UTC!
    opened_ms = 28_740_000
    closed_ms = 28_860_000
    count = count_expected_settlements(opened_ms, closed_ms, interval_hours=8)
    assert count == 1


def test_count_expected_settlements_2min_no_boundary_crossed():
    # Opened at 08:05:00 UTC (29,100,000 ms), closed at 08:07:00 UTC (29,220,000 ms).
    # Holding duration is 2 minutes, no settlement boundary crossed.
    opened_ms = 29_100_000
    closed_ms = 29_220_000
    count = count_expected_settlements(opened_ms, closed_ms, interval_hours=8)
    assert count == 0


def test_count_expected_settlements_multi_interval():
    # Opened at 00:01:00 UTC (60,000 ms), closed at 16:01:00 UTC (57,660,000 ms).
    # Crosses 08:00:00 UTC (28,800,000 ms) and 16:00:00 UTC (57,600,000 ms).
    opened_ms = 60_000
    closed_ms = 57_660_000
    assert count_expected_settlements(opened_ms, closed_ms, interval_hours=8) == 2

    # With 4-hour interval: crosses 04:00, 08:00, 12:00, 16:00 -> 4 settlements
    assert count_expected_settlements(opened_ms, closed_ms, interval_hours=4) == 4

    # With 1-hour interval: crosses 01:00 through 16:00 -> 16 settlements
    assert count_expected_settlements(opened_ms, closed_ms, interval_hours=1) == 16


def test_count_expected_settlements_with_offset():
    # Exchange has 8-hour interval, but settlements are at 02:00, 10:00, 18:00 UTC.
    # offset_ms = 2 * 3600_000 = 7,200,000 ms.
    offset_ms = 7_200_000
    # Window 01:50:00 UTC to 02:10:00 UTC -> crosses 02:00:00 UTC
    opened_ms = 6_600_000
    closed_ms = 7_800_000
    assert count_expected_settlements(opened_ms, closed_ms, interval_hours=8, offset_ms=offset_ms) == 1
    # Window 08:00:00 UTC (standard 8h boundary) is NOT a settlement for this offset
    assert count_expected_settlements(28_700_000, 28_900_000, interval_hours=8, offset_ms=offset_ms) == 0


# --- 2. get_real_leg_funding confirmed_zero vs missing_history ---

def test_get_real_leg_funding_confirmed_zero():
    # 2-minute trade not crossing any settlement schedule
    # Opened at 08:05 UTC, closed at 08:07 UTC.
    opened_ms = 29_100_000
    closed_ms = 29_220_000
    mock_client = MagicMock()
    mock_client.fetch_funding_history.return_value = []

    res = get_real_leg_funding(
        mock_client, "mexc", "BTC/USDT:USDT", opened_ms, closed_ms, closed_at_ms=closed_ms, interval_hours=8
    )
    # No settlement was scheduled, so empty history confirms 0.0 funding
    assert res == 0.0


def test_get_real_leg_funding_missing_history_when_settlement_expected():
    # 2-minute trade crossing 08:00 UTC boundary
    # Opened at 07:59 UTC, closed at 08:01 UTC.
    opened_ms = 28_740_000
    closed_ms = 28_860_000
    mock_client = MagicMock()
    mock_client.fetch_funding_history.return_value = []  # Empty! History missing or delayed

    res = get_real_leg_funding(
        mock_client, "mexc", "BTC/USDT:USDT", opened_ms, closed_ms, closed_at_ms=closed_ms, interval_hours=8
    )
    # Settlement was expected, but history is missing -> must return None (not 0.0!)
    assert res is None


def test_get_real_leg_funding_valid_settlement_filtered():
    opened_ms = 28_740_000
    closed_ms = 28_860_000
    mock_client = MagicMock()
    mock_client.fetch_funding_history.return_value = [
        {"timestamp": 20_000_000, "amount": 0.50},  # Pre-trade: MUST be rejected
        {"timestamp": 28_800_000, "amount": 0.12},  # Valid settlement within window
        {"timestamp": 30_000_000, "amount": 0.30},  # Post-trade: MUST be rejected
    ]

    res = get_real_leg_funding(
        mock_client, "mexc", "BTC/USDT:USDT", opened_ms, closed_ms, closed_at_ms=closed_ms, interval_hours=8
    )
    assert res == pytest.approx(0.12)


def test_get_real_leg_funding_partial_history_rejected_as_incomplete():
    """
    Position was open across two settlement boundaries (08:00 UTC and 16:00 UTC).
    Expected settlements = 2.
    If the exchange returns only 1 settlement record (e.g. truncated/delayed pagination),
    it MUST NOT be treated as complete verified funding!
    get_real_leg_funding must return None so the PnL is marked as estimated/incomplete.
    """
    opened_ms = 25_200_000   # 07:00 UTC
    closed_ms = 59_400_000   # 16:30 UTC
    # Expected settlements: 28,800,000 (08:00) and 57,600,000 (16:00) -> 2 expected
    assert count_expected_settlements(opened_ms, closed_ms, interval_hours=8) == 2

    mock_client = MagicMock()
    # Case 1: Partial history (1 record out of 2 expected boundaries)
    mock_client.fetch_funding_history.return_value = [
        {"timestamp": 28_800_000, "amount": 0.10},
    ]
    res_partial = get_real_leg_funding(
        mock_client, "mexc", "BTC/USDT:USDT", opened_ms, closed_ms, closed_at_ms=closed_ms, interval_hours=8
    )
    # Partial settlement history must return None (incomplete)
    assert res_partial is None

    # Case 2: Duplicate records at the same boundary (2 records, but both at 08:00 UTC; 16:00 is missing!)
    # Record count is 2 (== expected_settlements), but only 1 unique boundary is covered!
    mock_client.fetch_funding_history.return_value = [
        {"timestamp": 28_800_000, "amount": 0.10},
        {"timestamp": 28_800_050, "amount": 0.05},
    ]
    res_dup = get_real_leg_funding(
        mock_client, "mexc", "BTC/USDT:USDT", opened_ms, closed_ms, closed_at_ms=closed_ms, interval_hours=8
    )
    # Must still return None because 16:00 UTC boundary was never covered!
    assert res_dup is None

    # Case 3: Complete history (all 2 unique expected boundaries covered)
    mock_client.fetch_funding_history.return_value = [
        {"timestamp": 28_800_000, "amount": 0.10},
        {"timestamp": 57_600_000, "amount": 0.15},
    ]
    res_complete = get_real_leg_funding(
        mock_client, "mexc", "BTC/USDT:USDT", opened_ms, closed_ms, closed_at_ms=closed_ms, interval_hours=8
    )
    assert res_complete == pytest.approx(0.25)


def test_get_real_leg_funding_deduplicates_duplicate_boundary_records():
    """
    If multiple records are returned for the same boundary:
    1. Identical ID duplicate (e.g. pagination overlap)
    2. Identical unkeyed broadcast (id=None with same timestamp, amount, type).
    Deduplication must recognize both as duplicates, so total is 0.10 + 0.15 = 0.25 (NOT 0.35 or 0.45!).
    """
    opened_ms = 25_200_000   # 07:00 UTC
    closed_ms = 59_400_000   # 16:30 UTC
    # 2 expected boundaries: 28,800,000 (08:00) and 57,600,000 (16:00)
    mock_client = MagicMock()
    mock_client.fetch_funding_history.return_value = [
        {"id": "tx_1", "timestamp": 28_800_000, "amount": 0.10, "type": "funding"},
        {"id": "tx_1", "timestamp": 28_800_000, "amount": 0.10, "type": "funding"},  # Duplicate pagination of exact same ID
        {"id": "tx_16h_1", "timestamp": 57_600_000, "amount": 0.15, "type": "funding"},
    ]
    res = get_real_leg_funding(
        mock_client, "mexc", "BTC/USDT:USDT", opened_ms, closed_ms, closed_at_ms=closed_ms, interval_hours=8
    )
    assert res == pytest.approx(0.25)


def test_get_real_leg_funding_sums_distinct_transactions_with_same_amount_and_type():
    """
    Two distinct transactions with different non-null IDs (tx_a and tx_b)
    having the exact same amount (+0.10) and type ('funding')
    must BOTH be preserved and summed to +0.20, NOT collapsed down to +0.10.
    """
    opened_ms = 25_200_000   # 07:00 UTC
    closed_ms = 32_400_000   # 09:00 UTC
    mock_client = MagicMock()
    mock_client.fetch_funding_history.return_value = [
        {"id": "tx_a", "timestamp": 28_800_000, "amount": 0.10, "type": "funding"},
        {"id": "tx_b", "timestamp": 28_800_050, "amount": 0.10, "type": "funding"},
    ]
    res = get_real_leg_funding(
        mock_client, "mexc", "BTC/USDT:USDT", opened_ms, closed_ms, closed_at_ms=closed_ms, interval_hours=8
    )
    assert res == pytest.approx(0.20)


def test_get_real_leg_funding_complementary_sub_records_summed():
    """
    If an exchange legitimately reports complementary sub-records for the same boundary
    (e.g. gross funding payment + settlement deduction with opposite signs or distinct types),
    they are combined properly into the net settlement.
    """
    opened_ms = 25_200_000   # 07:00 UTC
    closed_ms = 32_400_000   # 09:00 UTC
    # 1 expected boundary: 28,800,000 (08:00)
    mock_client = MagicMock()
    mock_client.fetch_funding_history.return_value = [
        {"id": "tx_gross", "timestamp": 28_800_000, "amount": 0.10, "type": "funding"},
        {"id": "tx_fee", "timestamp": 28_800_005, "amount": -0.005, "type": "settlement"},
    ]
    res = get_real_leg_funding(
        mock_client, "mexc", "BTC/USDT:USDT", opened_ms, closed_ms, closed_at_ms=closed_ms, interval_hours=8
    )
    assert res == pytest.approx(0.095)


def test_get_real_leg_funding_preserves_distinct_components_with_identical_amounts():
    """
    If multiple records on the same boundary have the same amount but represent distinct,
    recognized settlement components (e.g. funding payment +0.10 and settlement +0.10),
    they must BOTH be preserved and summed to +0.20, NOT erroneously deduplicated down to +0.10.
    """
    opened_ms = 25_200_000   # 07:00 UTC
    closed_ms = 32_400_000   # 09:00 UTC
    mock_client = MagicMock()
    mock_client.fetch_funding_history.return_value = [
        {"id": "tx_a", "timestamp": 28_800_000, "amount": 0.10, "type": "funding"},
        {"id": "tx_b", "timestamp": 28_800_010, "amount": 0.10, "type": "settlement"},
    ]
    res = get_real_leg_funding(
        mock_client, "mexc", "BTC/USDT:USDT", opened_ms, closed_ms, closed_at_ms=closed_ms, interval_hours=8
    )
    assert res == pytest.approx(0.20)


def test_get_real_leg_funding_rejects_same_id_with_conflicting_amounts():
    """
    If an exchange returns the same transaction ID with different amounts or types,
    this represents a data conflict/inconsistency. The system must fail-closed (return None)
    and not silently ignore the conflict.
    """
    opened_ms = 25_200_000   # 07:00 UTC
    closed_ms = 32_400_000   # 09:00 UTC
    mock_client = MagicMock()
    mock_client.fetch_funding_history.return_value = [
        {"id": "tx_same", "timestamp": 28_800_000, "amount": 0.10, "type": "funding"},
        {"id": "tx_same", "timestamp": 28_800_000, "amount": 0.25, "type": "funding"},  # Conflicting amount!
    ]
    res = get_real_leg_funding(
        mock_client, "mexc", "BTC/USDT:USDT", opened_ms, closed_ms, closed_at_ms=closed_ms, interval_hours=8
    )
    assert res is None


def test_get_real_leg_funding_excludes_disallowed_ledger_types():
    """
    Non-settlement ledger entries (such as trades or transfers) occurring in the settlement window
    must be ignored from the funding total.
    """
    opened_ms = 25_200_000   # 07:00 UTC
    closed_ms = 32_400_000   # 09:00 UTC
    mock_client = MagicMock()
    mock_client.fetch_funding_history.return_value = [
        {"id": "tx_trade", "timestamp": 28_800_000, "amount": 5.0, "type": "trade"},
        {"id": "tx_funding", "timestamp": 28_800_000, "amount": 0.12, "type": "funding"},
    ]
    res = get_real_leg_funding(
        mock_client, "mexc", "BTC/USDT:USDT", opened_ms, closed_ms, closed_at_ms=closed_ms, interval_hours=8
    )
    assert res == pytest.approx(0.12)


def test_get_real_leg_funding_handles_numeric_string_timestamp():
    """
    If an exchange adapter returns item['timestamp'] as a numeric string (e.g. "28800000"),
    _normalize_timestamp_ms must parse it properly.
    """
    opened_ms = 25_200_000   # 07:00 UTC
    closed_ms = 32_400_000   # 09:00 UTC
    mock_client = MagicMock()
    mock_client.fetch_funding_history.return_value = [
        {"id": "tx_str_ts", "timestamp": "28800000", "amount": 0.12, "type": "funding"},
    ]
    res = get_real_leg_funding(
        mock_client, "mexc", "BTC/USDT:USDT", opened_ms, closed_ms, closed_at_ms=closed_ms, interval_hours=8
    )
    assert res == pytest.approx(0.12)


def test_get_real_leg_funding_ambiguous_conflicting_records_rejected():
    """
    If an exchange returns multiple unkeyed records (id=None) with different amounts
    for a single settlement boundary (unresolvable anomaly), it must fail-safe to None (estimated/incomplete)
    instead of guessing or creating fictitious PnL.
    """
    opened_ms = 25_200_000   # 07:00 UTC
    closed_ms = 32_400_000   # 09:00 UTC
    # 1 expected boundary: 28,800,000 (08:00)
    mock_client = MagicMock()
    mock_client.fetch_funding_history.return_value = [
        {"id": None, "timestamp": 28_800_000, "amount": 0.10, "type": "funding"},
        {"id": None, "timestamp": 28_800_050, "amount": 0.25, "type": "funding"},  # Conflicting unkeyed payment!
    ]
    res = get_real_leg_funding(
        mock_client, "mexc", "BTC/USDT:USDT", opened_ms, closed_ms, closed_at_ms=closed_ms, interval_hours=8
    )
    # Must fail-safe to None (incomplete/unverified)
    assert res is None


def test_get_real_leg_funding_zero_expected_settlements_strictly_zero():
    """
    When expected_count == 0 (holding window does not cross any scheduled boundary),
    funding must be strictly 0.0 even if stray unmapped records are returned.
    """
    opened_ms = 30_000_000   # 08:20 UTC
    closed_ms = 31_000_000   # 08:36 UTC
    mock_client = MagicMock()
    mock_client.fetch_funding_history.return_value = [
        {"id": "tx_stray", "timestamp": 30_500_000, "amount": 0.15, "type": "funding"},
    ]
    res = get_real_leg_funding(
        mock_client, "mexc", "BTC/USDT:USDT", opened_ms, closed_ms, closed_at_ms=closed_ms, interval_hours=8
    )
    assert res == pytest.approx(0.0)


def test_get_real_leg_funding_rejects_substring_fake_types():
    """
    Records with fake substring types like 'not_funding_adjustment' must be rejected
    and not treated as valid funding settlement.
    """
    opened_ms = 25_200_000   # 07:00 UTC
    closed_ms = 32_400_000   # 09:00 UTC
    mock_client = MagicMock()
    mock_client.fetch_funding_history.return_value = [
        {"id": "tx_fake", "timestamp": 28_800_000, "amount": 0.10, "type": "not_funding_adjustment"},
    ]
    res = get_real_leg_funding(
        mock_client, "okx", "BTC/USDT:USDT", opened_ms, closed_ms, closed_at_ms=closed_ms, interval_hours=8
    )
    assert res is None


def test_get_real_leg_funding_excludes_unmapped_records():
    """
    Records that do not map to any expected settlement boundary within tolerance (e.g. stray 04:00 record)
    must be excluded and NOT added to the settlement total.
    """
    opened_ms = 25_200_000   # 07:00 UTC
    closed_ms = 32_400_000   # 09:00 UTC
    # 1 expected boundary: 28,800,000 (08:00)
    mock_client = MagicMock()
    mock_client.fetch_funding_history.return_value = [
        {"id": "tx_stray", "timestamp": 14_400_000, "amount": 0.50, "type": "funding"},  # 04:00 stray record (outside window/tolerance)
        {"id": "tx_8h", "timestamp": 28_800_000, "amount": 0.12, "type": "funding"},
    ]
    res = get_real_leg_funding(
        mock_client, "mexc", "BTC/USDT:USDT", opened_ms, closed_ms, closed_at_ms=closed_ms, interval_hours=8
    )
    assert res == pytest.approx(0.12)


# --- 3. Actual close timestamping during late finalization ---

def test_late_finalization_ignores_post_close_settlements():
    """
    Position was opened at 07:30 UTC and closed flat at 07:50 UTC (before 08:00 UTC settlement).
    However, finalization is run 40 minutes late, at 08:30 UTC.
    Because unwound_at_ms is 07:50 UTC, the 08:00 UTC settlement must NOT be counted!
    """
    opened_ms = 27_000_000   # 07:30 UTC
    unwound_ms = 28_200_000  # 07:50 UTC (flat before 08:00 UTC)
    late_now_ms = 30_600_000 # 08:30 UTC (after 08:00 UTC)

    position = {
        "base_asset": "TEST",
        "qty": 10.0,
        "opened_at_ms": opened_ms,
        "leg_a": {"exchange": "okx", "symbol": "TEST/USDT", "market_type": "spot"},
        "leg_b": {
            "exchange": "mexc",
            "symbol": "TEST/USDT:USDT",
            "market_type": "linear_perpetual",
            "interval_hours": 8,
            "current_funding_rate": 0.001,
        },
    }

    mock_client = MagicMock()
    # MEXC history endpoint has a settlement at 08:00 UTC (which happened after trade was already flat)
    mock_client.fetch_funding_history.return_value = [
        {"timestamp": 28_800_000, "amount": 0.50},
    ]
    exchanges = {"okx": MagicMock(), "mexc": mock_client}

    # Pass closed_at_ms = unwound_ms (07:50 UTC)
    funding_res = calculate_position_funding(
        position, exchanges=exchanges, curr_ms=late_now_ms, closed_at_ms=unwound_ms
    )

    # Because position closed at 07:50 UTC, expected settlements is 0,
    # and the 08:00 UTC settlement item was strictly after closed_at_ms so it was ignored!
    assert funding_res[0] == 0.0
    assert funding_res.funding_source == "settlement"


# --- 4. Adaptive net-edge execution guard ---

def test_leg_b_retry_aborted_on_negative_net_edge():
    """
    Leg A bought at 100.00.
    Initial spread was 0.20% (Leg B price 100.20).
    Market on B moves: top bid drops to 100.08 (+0.08% gross spread).
    Even though gross spread (+0.08%) is positive and > -0.5%,
    required costs (entry fees ~0.13% + exit fees ~0.13% + slippage 0.05% + buffer 0.05% = 0.36%)
    mean Net Edge is -0.28% (NEGATIVE!).
    The guard must abort the market retry to prevent executing into a guaranteed loss.
    """
    mock_client = MagicMock()
    mock_client.create_order.return_value = {"id": "ord_lim_1", "filled": 0.0, "status": "open"}
    mock_client.fetch_order_book.return_value = {
        "bids": [[100.08, 10.0]],
        "asks": [[100.10, 10.0]],
    }
    executor = DeltaNeutralExecutor()
    executor.max_leg_b_retries = 1

    filled_b, order_b, err = executor._fill_leg_b_with_retries(
        ex_b="mexc",
        client_b=mock_client,
        sym_b="TEST/USDT:USDT",
        side_b="sell",
        target_qty_b=1.0,
        price_b=100.20,
        price_a=100.00,
        side_a="buy",
        leg_a={"exchange": "okx", "market_type": "spot"},
        leg_b={"exchange": "mexc", "symbol": "TEST/USDT:USDT"},
        min_net_edge=0.0005,
    )

    assert filled_b == 0.0
    assert "aborted_market_retry_adverse_edge" in str(err)
    assert "net_edge=" in str(err)


def test_leg_b_retry_fail_closed_when_price_unverifiable():
    """
    If fetch_order_book and fetch_ticker throw an exception or return empty,
    the guard must fail-closed (abort market retry) instead of blindly submitting market order.
    """
    mock_client = MagicMock()
    mock_client.create_order.return_value = {"id": "ord_lim_1", "filled": 0.0, "status": "open"}
    mock_client.fetch_order_book.side_effect = Exception("network timeout connecting to exchange B")
    mock_client.fetch_ticker.side_effect = Exception("network timeout")

    executor = DeltaNeutralExecutor()
    executor.max_leg_b_retries = 1

    filled_b, order_b, err = executor._fill_leg_b_with_retries(
        ex_b="mexc",
        client_b=mock_client,
        sym_b="TEST/USDT:USDT",
        side_b="sell",
        target_qty_b=1.0,
        price_b=100.20,
        price_a=100.00,
        side_a="buy",
    )

    assert filled_b == 0.0
    assert "aborted_market_retry_fail_closed" in str(err)


def test_leg_b_retry_fail_closed_when_price_a_missing_or_invalid():
    """
    If price_a is missing (None) or non-positive (<= 0), the guard MUST immediately
    abort the market retry without executing, failing closed with a clear reason.
    """
    mock_client = MagicMock()
    mock_client.create_order.return_value = {"id": "ord_lim_1", "filled": 0.0, "status": "open"}
    executor = DeltaNeutralExecutor()
    executor.max_leg_b_retries = 1

    # Case 1: price_a is None
    filled_b, order_b, err = executor._fill_leg_b_with_retries(
        ex_b="mexc",
        client_b=mock_client,
        sym_b="TEST/USDT:USDT",
        side_b="sell",
        target_qty_b=1.0,
        price_b=100.20,
        price_a=None,
        side_a="buy",
    )
    assert filled_b == 0.0
    assert "aborted_market_retry_fail_closed: invalid comparison parameters" in str(err)

    # Case 2: price_a <= 0
    filled_b, order_b, err = executor._fill_leg_b_with_retries(
        ex_b="mexc",
        client_b=mock_client,
        sym_b="TEST/USDT:USDT",
        side_b="sell",
        target_qty_b=1.0,
        price_b=100.20,
        price_a=-5.0,
        side_a="buy",
    )
    assert filled_b == 0.0
    assert "aborted_market_retry_fail_closed: invalid comparison parameters" in str(err)

    # Case 3: price_a is NaN
    filled_b, order_b, err = executor._fill_leg_b_with_retries(
        ex_b="mexc",
        client_b=mock_client,
        sym_b="TEST/USDT:USDT",
        side_b="sell",
        target_qty_b=1.0,
        price_b=100.20,
        price_a=float("nan"),
        side_a="buy",
    )
    assert filled_b == 0.0
    assert "aborted_market_retry_fail_closed: invalid comparison parameters" in str(err)

    # Case 4: price_a is Infinity
    filled_b, order_b, err = executor._fill_leg_b_with_retries(
        ex_b="mexc",
        client_b=mock_client,
        sym_b="TEST/USDT:USDT",
        side_b="sell",
        target_qty_b=1.0,
        price_b=100.20,
        price_a=float("inf"),
        side_a="buy",
    )
    assert filled_b == 0.0
    assert "aborted_market_retry_fail_closed: invalid comparison parameters" in str(err)


def test_leg_b_retry_fail_closed_when_side_missing_or_invalid():
    """
    If side_a or side_b is missing or not in ('buy', 'sell'), the guard MUST abort market retry.
    """
    mock_client = MagicMock()
    mock_client.create_order.return_value = {"id": "ord_lim_1", "filled": 0.0, "status": "open"}
    executor = DeltaNeutralExecutor()
    executor.max_leg_b_retries = 1

    # side_a is None
    filled_b, order_b, err = executor._fill_leg_b_with_retries(
        ex_b="mexc",
        client_b=mock_client,
        sym_b="TEST/USDT:USDT",
        side_b="sell",
        target_qty_b=1.0,
        price_b=100.20,
        price_a=100.0,
        side_a=None,
    )
    assert filled_b == 0.0
    assert "aborted_market_retry_fail_closed: invalid comparison parameters" in str(err)

    # side_a is invalid string
    filled_b, order_b, err = executor._fill_leg_b_with_retries(
        ex_b="mexc",
        client_b=mock_client,
        sym_b="TEST/USDT:USDT",
        side_b="sell",
        target_qty_b=1.0,
        price_b=100.20,
        price_a=100.0,
        side_a="arbitrary_side",
    )
    assert filled_b == 0.0
    assert "aborted_market_retry_fail_closed: invalid comparison parameters" in str(err)

    # side_b is invalid string
    filled_b, order_b, err = executor._fill_leg_b_with_retries(
        ex_b="mexc",
        client_b=mock_client,
        sym_b="TEST/USDT:USDT",
        side_b="invalid_side",
        target_qty_b=1.0,
        price_b=100.20,
        price_a=100.0,
        side_a="buy",
    )
    assert filled_b == 0.0
    assert "aborted_market_retry_fail_closed: invalid comparison parameters" in str(err)


def test_leg_b_retry_fail_closed_when_curr_b_nan_or_inf():
    """
    If orderbook/ticker returns NaN or Inf for curr_b, the guard must fail closed.
    """
    mock_client = MagicMock()
    mock_client.create_order.return_value = {"id": "ord_lim_1", "filled": 0.0, "status": "open"}
    mock_client.fetch_order_book.return_value = {"bids": [[float("nan"), 10.0]]}
    mock_client.fetch_ticker.return_value = {"bid": float("nan")}
    executor = DeltaNeutralExecutor()
    executor.max_leg_b_retries = 1

    filled_b, order_b, err = executor._fill_leg_b_with_retries(
        ex_b="mexc",
        client_b=mock_client,
        sym_b="TEST/USDT:USDT",
        side_b="sell",
        target_qty_b=1.0,
        price_b=100.20,
        price_a=100.0,
        side_a="buy",
    )
    assert filled_b == 0.0
    assert "aborted_market_retry_fail_closed: cannot verify book/ticker" in str(err)


def test_leg_b_retry_proceeds_when_net_edge_positive():
    """
    Leg A bought at 100.00.
    Leg B bid is 100.80 (+0.80% gross spread).
    Required spread is ~0.36%. Net edge is +0.44% (POSITIVE).
    Retry attempt 1 should proceed and execute market order.
    """
    mock_client = MagicMock()
    # Attempt 0 (limit) returns unfilled:
    # Attempt 1 (market) fills:
    def create_order(symbol, ord_type, side, amount, price=None, params=None):
        if ord_type == "limit":
            return {"id": "ord_lim_1", "filled": 0.0, "status": "open"}
        return {"id": "ord_mkt_2", "filled": 1.0, "status": "closed", "average": 100.80}

    mock_client.create_order.side_effect = create_order
    mock_client.fetch_order_book.return_value = {
        "bids": [[100.80, 10.0]],
        "asks": [[100.82, 10.0]],
    }
    mock_client.fetch_positions.return_value = [{"symbol": "TEST/USDT:USDT", "contracts": 1.0}]

    executor = DeltaNeutralExecutor()
    executor.max_leg_b_retries = 1

    filled_b, order_b, err = executor._fill_leg_b_with_retries(
        ex_b="mexc",
        client_b=mock_client,
        sym_b="TEST/USDT:USDT",
        side_b="sell",
        target_qty_b=1.0,
        price_b=100.80,
        price_a=100.00,
        side_a="buy",
    )

    assert filled_b == 1.0
    assert order_b is not None
    assert order_b.get("id") == "ord_mkt_2"


# --- 5. Symbol safety & fee hierarchy ---

def test_is_spot_leg_symbol_safety():
    assert is_spot_leg({"market_type": "spot", "symbol": "BTC/USDT"}) is True
    assert is_spot_leg({"market_type": "linear_perpetual", "symbol": "BTC/USDT:USDT"}) is False
    assert is_spot_leg({"symbol": "BTC/USDT:USDT"}) is False
    assert is_spot_leg({"symbol": "BTC-USDT-SWAP"}) is False
    assert is_spot_leg({"symbol": "BTC/USDT"}) is True
    # Ambiguous symbol without slash or type: must NOT assume spot
    assert is_spot_leg({"symbol": "BTCUSDT"}) is False


def test_get_taker_fee_rate_override():
    # Direct per-leg override takes priority
    leg = {"exchange": "okx", "market_type": "spot", "taker_fee_rate": 0.0003}
    assert get_taker_fee_rate(leg) == pytest.approx(0.0003)

    # Ambiguous symbol gets conservative perp rate
    ambig_leg = {"exchange": "okx", "symbol": "XYZ"}
    assert get_taker_fee_rate(ambig_leg) == pytest.approx(0.0005)


# --- 6. Actual fill timestamp tracking in unwind ---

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

def test_postgres_store_record_closed_trade_idempotency():
    import threading
    from db import PostgresStore

    class InMemoryPostgresCursor:
        def __init__(self, conn):
            self.conn = conn

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, query, params=None):
            q = query.strip()
            with self.conn.lock:
                self.conn.executed_queries.append((q, params))
                if "ON CONFLICT" in q and "INSERT INTO closed_trades" in q:
                    base_asset = params[0]
                    opened_at_ms = params[16]
                    pnl_status = params[14]
                    net_pnl = params[13]
                    existing = next((r for r in self.conn.rows if r["base_asset"] == base_asset and r["opened_at_ms"] == opened_at_ms), None)
                    if existing:
                        existing["pnl_status"] = pnl_status
                        existing["net_pnl_usdt"] = net_pnl
                        return
                    new_id = len(self.conn.rows) + 1
                    self.conn.rows.append({
                        "id": new_id,
                        "base_asset": base_asset,
                        "opened_at_ms": opened_at_ms,
                        "pnl_status": pnl_status,
                        "net_pnl_usdt": net_pnl,
                    })
                    return
                elif "SELECT id FROM closed_trades WHERE base_asset = %s AND opened_at_ms = %s" in q:
                    base_asset, opened_at_ms = params[0], params[1]
                    for r in self.conn.rows:
                        if r["base_asset"] == base_asset and r["opened_at_ms"] == opened_at_ms:
                            self.conn.last_select = (r["id"],)
                            return
                    self.conn.last_select = None
                elif "INSERT INTO closed_trades" in q:
                    new_id = len(self.conn.rows) + 1
                    base_asset = params[0]
                    opened_at_ms = params[16]
                    pnl_status = params[14]
                    net_pnl = params[13]
                    self.conn.rows.append({
                        "id": new_id,
                        "base_asset": base_asset,
                        "opened_at_ms": opened_at_ms,
                        "pnl_status": pnl_status,
                        "net_pnl_usdt": net_pnl,
                    })
                elif "UPDATE closed_trades SET" in q:
                    trade_id = params[-1]
                    for r in self.conn.rows:
                        if r["id"] == trade_id:
                            r["pnl_status"] = params[10]
                            r["net_pnl_usdt"] = params[9]
                elif "SELECT COUNT(*)" in q:
                    v_rows = [r for r in self.conn.rows if r["pnl_status"] == "verified"]
                    est_rows = [r for r in self.conn.rows if r["pnl_status"] == "estimated"]
                    inc_rows = [r for r in self.conn.rows if r["pnl_status"] not in ("verified", "estimated")]
                    v_net = sum(r["net_pnl_usdt"] for r in v_rows)
                    self.conn.last_select = (
                        len(self.conn.rows),
                        len(v_rows),
                        1.0,
                        0.1,
                        v_net,
                        len(v_rows),
                        0,
                        v_net,
                        len(est_rows),
                        0.0,
                        len(inc_rows),
                    )
                elif "FROM closed_trades" in q:
                    pass

        def fetchone(self):
            return self.conn.last_select

        def fetchall(self):
            with self.conn.lock:
                v_rows = [r for r in self.conn.rows if r["pnl_status"] == "verified"]
                if v_rows:
                    return [("verified", len(v_rows), 1.0, 0.1, sum(r["net_pnl_usdt"] for r in v_rows), len(v_rows), 0)]
                return []

    class InMemoryPostgresConn:
        def __init__(self):
            self.lock = threading.Lock()
            self.executed_queries = []
            self.rows = []
            self.last_select = None

        def cursor(self):
            return InMemoryPostgresCursor(self)

    fake_conn = InMemoryPostgresConn()
    store = PostgresStore(conn=fake_conn)

    pos = {
        "base_asset": "BTC",
        "qty": 0.05,
        "opened_at_ms": 28_500_000,
        "leg_a": {"exchange": "okx"},
        "leg_b": {"exchange": "mexc"},
    }
    unwind_res = {"closed_at_ms": 29_100_000}
    pnl = {
        "realized_pnl_usdt": 1.0,
        "fees_usdt": 0.1,
        "net_pnl_usdt": 0.9,
        "pnl_status": "verified",
        "funding_usdt": 0.0,
        "fee_source_a": "actual",
        "fee_source_b": "actual",
        "funding_source": "settlement",
    }

    # 1. First record_closed_trade call (insert)
    store.record_closed_trade(pos, unwind_res, pnl, close_reason="target_reached")
    assert len(fake_conn.rows) == 1
    assert fake_conn.rows[0]["id"] == 1
    assert fake_conn.rows[0]["net_pnl_usdt"] == 0.9

    # 2. Second record_closed_trade call for the same position (idempotent update)
    pnl_updated = dict(pnl, net_pnl_usdt=0.95)
    store.record_closed_trade(pos, unwind_res, pnl_updated, close_reason="retry_duplicate")
    # MUST still be 1 row, updated in place!
    assert len(fake_conn.rows) == 1
    assert fake_conn.rows[0]["net_pnl_usdt"] == 0.95

    # 3. Verify summary reflects exactly 1 trade
    summary = store.realized_pnl_summary()
    assert summary["verified_trades"] == 1
    assert summary["verified_net_pnl_usdt"] == 0.95


def test_postgres_store_atomic_upsert_concurrency():
    """
    Simulate concurrent executions of record_closed_trade() for the same position.
    In a high-throughput or race condition scenario, atomic ON CONFLICT UPSERT guarantees
    that only one row exists for (base_asset, opened_at_ms) without throwing duplicate key errors.
    """
    import threading
    from db import PostgresStore

    # Reuse the InMemoryPostgresConn from test_postgres_store_record_closed_trade_idempotency
    class InMemoryPostgresCursor:
        def __init__(self, conn):
            self.conn = conn

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, query, params=None):
            q = query.strip()
            with self.conn.lock:
                self.conn.executed_queries.append((q, params))
                if "ON CONFLICT" in q and "INSERT INTO closed_trades" in q:
                    base_asset = params[0]
                    opened_at_ms = params[16]
                    pnl_status = params[14]
                    net_pnl = params[13]
                    existing = next((r for r in self.conn.rows if r["base_asset"] == base_asset and r["opened_at_ms"] == opened_at_ms), None)
                    if existing:
                        existing["pnl_status"] = pnl_status
                        existing["net_pnl_usdt"] = net_pnl
                        return
                    new_id = len(self.conn.rows) + 1
                    self.conn.rows.append({
                        "id": new_id,
                        "base_asset": base_asset,
                        "opened_at_ms": opened_at_ms,
                        "pnl_status": pnl_status,
                        "net_pnl_usdt": net_pnl,
                    })
                    return
                elif "INSERT INTO closed_trades" in q:
                    new_id = len(self.conn.rows) + 1
                    self.conn.rows.append({
                        "id": new_id,
                        "base_asset": params[0],
                        "opened_at_ms": params[16],
                        "pnl_status": params[14],
                        "net_pnl_usdt": params[13],
                    })

    class InMemoryPostgresConn:
        def __init__(self):
            self.lock = threading.Lock()
            self.executed_queries = []
            self.rows = []

        def cursor(self):
            return InMemoryPostgresCursor(self)

    fake_conn = InMemoryPostgresConn()
    store = PostgresStore(conn=fake_conn)

    pos = {
        "base_asset": "SOL",
        "qty": 10.0,
        "opened_at_ms": 30_000_000,
        "leg_a": {"exchange": "okx"},
        "leg_b": {"exchange": "mexc"},
    }
    unwind_res = {"closed_at_ms": 30_500_000}

    errors = []

    def worker(i):
        try:
            pnl = {
                "realized_pnl_usdt": 1.0 + i,
                "fees_usdt": 0.1,
                "net_pnl_usdt": 0.9 + i,
                "pnl_status": "verified",
                "funding_usdt": 0.0,
                "fee_source_a": "actual",
                "fee_source_b": "actual",
                "funding_source": "settlement",
            }
            store.record_closed_trade(pos, unwind_res, pnl, close_reason=f"worker_{i}")
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(errors) == 0
    # Exactly one row must exist for this SOL position!
    sol_rows = [r for r in fake_conn.rows if r["base_asset"] == "SOL"]
    assert len(sol_rows) == 1
    assert sol_rows[0]["opened_at_ms"] == 30_000_000


def test_postgres_store_upsert_failure_raises_on_postgres():
    """
    On a PostgreSQL connection (is_postgres = True), if atomic UPSERT fails
    (e.g. database error or schema constraint failure), record_closed_trade()
    MUST raise the exception and NOT silently degrade into non-atomic SELECT-then-UPDATE/INSERT.
    """
    from db import PostgresStore

    class FailingPostgresCursor:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def execute(self, query, params=None):
            if "ON CONFLICT" in query:
                raise RuntimeError("simulated PostgreSQL syntax/constraint failure")

    class FakePsycopgConnection:
        __module__ = "psycopg.connection"

        def cursor(self):
            return FailingPostgresCursor()

    real_pg_like_conn = FakePsycopgConnection()
    store = PostgresStore(conn=real_pg_like_conn)

    pos = {
        "base_asset": "BTC",
        "qty": 0.05,
        "opened_at_ms": 28_500_000,
        "leg_a": {"exchange": "okx"},
        "leg_b": {"exchange": "mexc"},
    }
    unwind_res = {"closed_at_ms": 29_100_000}
    pnl = {
        "realized_pnl_usdt": 1.0,
        "fees_usdt": 0.1,
        "net_pnl_usdt": 0.9,
        "pnl_status": "verified",
        "funding_usdt": 0.0,
        "fee_source_a": "actual",
        "fee_source_b": "actual",
        "funding_source": "settlement",
    }

    with pytest.raises(RuntimeError, match="simulated PostgreSQL syntax/constraint failure"):
        store.record_closed_trade(pos, unwind_res, pnl, close_reason="error_test")






def test_get_real_leg_funding_paginates_beyond_exchange_page_limit():
    opened_ms = 1
    closed_ms = 60 * 3_600_000 + 1
    first_page = [
        {"timestamp": hour * 3_600_000, "amount": 0.01}
        for hour in range(1, 51)
    ]
    second_page = [
        {"timestamp": hour * 3_600_000, "amount": 0.01}
        for hour in range(51, 61)
    ]
    mock_client = MagicMock()

    def fetch_page(symbol, since=None, limit=None):
        assert limit == 50
        return first_page if since == opened_ms else second_page

    mock_client.fetch_funding_history.side_effect = fetch_page

    result = get_real_leg_funding(
        mock_client,
        "mexc",
        "BTC/USDT:USDT",
        opened_ms,
        closed_ms,
        closed_at_ms=closed_ms,
        interval_hours=1,
    )

    assert result == pytest.approx(0.60)
    assert mock_client.fetch_funding_history.call_count == 2
    assert mock_client.fetch_funding_history.call_args_list[1].kwargs["since"] == (
        50 * 3_600_000 + 1
    )


def test_get_real_leg_funding_fails_closed_when_pagination_cannot_advance():
    opened_ms = 1
    closed_ms = 51 * 3_600_000 + 1
    repeated_page = [
        {"timestamp": hour * 3_600_000, "amount": 0.01}
        for hour in range(1, 51)
    ]
    mock_client = MagicMock()
    mock_client.fetch_funding_history.return_value = repeated_page

    result = get_real_leg_funding(
        mock_client,
        "mexc",
        "BTC/USDT:USDT",
        opened_ms,
        closed_ms,
        closed_at_ms=closed_ms,
        interval_hours=1,
    )

    assert result is None
