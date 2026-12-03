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


