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
)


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


# --- 6. DB persistence and idempotency integration test ---

def test_postgres_store_record_closed_trade_idempotency():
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
            self.conn.executed_queries.append((q, params))
            if "SELECT id FROM closed_trades WHERE base_asset = %s AND opened_at_ms = %s" in q:
                base_asset, opened_at_ms = params[0], params[1]
                for r in self.conn.rows:
                    if r["base_asset"] == base_asset and r["opened_at_ms"] == opened_at_ms:
                        self.conn.last_select = (r["id"],)
                        return
                self.conn.last_select = None
            elif "INSERT INTO closed_trades" in q:
                # v3_params: (base_asset, profile_id, qty, ..., opened_at_ms, ...)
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
                # Update existing row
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
            # Return rows for realized_pnl_summary
            # Query in db.py:
            # SELECT pnl_status, COUNT(*), SUM(realized_pnl_usdt), SUM(fees_usdt), SUM(net_pnl_usdt),
            #        COUNT(*) FILTER (WHERE net_pnl_usdt > 0), COUNT(*) FILTER (WHERE net_pnl_usdt < 0)
            # GROUP BY pnl_status
            v_rows = [r for r in self.conn.rows if r["pnl_status"] == "verified"]
            if v_rows:
                return [("verified", len(v_rows), 1.0, 0.1, sum(r["net_pnl_usdt"] for r in v_rows), len(v_rows), 0)]
            return []

    class InMemoryPostgresConn:
        def __init__(self):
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

