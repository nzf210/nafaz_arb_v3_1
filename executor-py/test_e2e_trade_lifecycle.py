"""
End-to-End Trade Lifecycle Integration Test.

Tests the full lifecycle:
unwind_route() -> _store_pnl() -> _finalize_position() -> calculate_position_funding()
-> compute_realized_pnl() -> record_closed_trade() -> realized_pnl_summary()

Proves that:
1. When funding is fetched during finalization, both funding_usdt AND funding_source ("settlement")
   are propagated together into unwind_result and pnl.
2. pnl_status is promoted to "verified" (not trapped as "incomplete").
3. closed_trades table persists fee_source_a, fee_source_b, funding_source, and pnl_status.
4. realized_pnl_summary() correctly counts the trade in verified_trades and verified_net_pnl_usdt.
"""

import pytest
import time
from unittest.mock import MagicMock
from execution import DeltaNeutralExecutor
from watchdog import RiskWatchdog
from pnl import compute_realized_pnl, calculate_position_funding


class MockDBStore:
    def __init__(self):
        self.closed_trades = []

    def record_closed_trade(self, position, unwind_result, pnl, close_reason):
        base_asset = position.get("base_asset")
        opened_at_ms = position.get("opened_at_ms")
        trade_record = {
            "base_asset": base_asset,
            "opened_at_ms": opened_at_ms,
            "qty": position.get("qty"),
            "realized_pnl_usdt": pnl.get("realized_pnl_usdt"),
            "fees_usdt": pnl.get("fees_usdt"),
            "net_pnl_usdt": pnl.get("net_pnl_usdt"),
            "pnl_status": pnl.get("pnl_status"),
            "fee_status": pnl.get("fee_status"),
            "fee_source_a": pnl.get("fee_source_a"),
            "fee_source_b": pnl.get("fee_source_b"),
            "funding_source": pnl.get("funding_source"),
            "funding_usdt": pnl.get("funding_usdt"),
            "close_reason": close_reason,
            "unwind_cost_usdt": pnl.get("unwind_cost_usdt", 0.0),
        }
        for i, existing in enumerate(self.closed_trades):
            if existing.get("base_asset") == base_asset and existing.get("opened_at_ms") == opened_at_ms:
                self.closed_trades[i] = trade_record
                return True
        self.closed_trades.append(trade_record)
        return True

    def realized_pnl_summary(self):
        v_trades = [t for t in self.closed_trades if t.get("pnl_status") == "verified"]
        est_trades = [t for t in self.closed_trades if t.get("pnl_status") == "estimated"]
        inc_trades = [t for t in self.closed_trades if t.get("pnl_status") not in ("verified", "estimated")]

        v_gross = sum(float(t.get("realized_pnl_usdt") or 0.0) for t in v_trades)
        v_fees = sum(float(t.get("fees_usdt") or 0.0) for t in v_trades)
        v_net = sum(float(t.get("net_pnl_usdt") or 0.0) for t in v_trades)

        return {
            "trades": len(self.closed_trades),
            "verified_trades": len(v_trades),
            "verified_gross_pnl_usdt": v_gross,
            "verified_fees_usdt": v_fees,
            "verified_net_pnl_usdt": v_net,
            "verified_wins": sum(1 for t in v_trades if (t.get("net_pnl_usdt") or 0.0) > 0),
            "verified_losses": sum(1 for t in v_trades if (t.get("net_pnl_usdt") or 0.0) < 0),
            "estimated_trades": len(est_trades),
            "estimated_net_pnl_usdt": sum(float(t.get("net_pnl_usdt") or 0.0) for t in est_trades),
            "incomplete_trades": len(inc_trades),
            "net_pnl_usdt": v_net,
            "realized_pnl_usdt": v_gross,
            "fees_usdt": v_fees,
        }


def test_e2e_position_unwind_to_verified_pnl_summary():
    """
    Simulates a live trade:
    - Entry: Buy 100 BLUR at 0.2500 on OKX Spot (entry fee = 0.02 USDT)
             Sell 100 BLUR at 0.2520 on MEXC Perp (entry fee = 0.02016 USDT)
    - Open time: 10,000 ms, closed at 20,000 ms
    - Exit Unwind: Sell 100 BLUR at 0.2510 on OKX Spot (exit fee = 0.02008 USDT)
                   Buy 100 BLUR at 0.2505 on MEXC Perp (exit fee = 0.02004 USDT)
    - Funding: MEXC has real funding settlement of +0.015 USDT during trade window.
    """
    # Realistic UTC timestamps:
    # 08:00:00 UTC = 28,800,000 ms.
    # Opened at 07:55:00 UTC (28,500,000 ms), closed at 08:05:00 UTC (29,100,000 ms).
    opened_ms = 28_500_000
    closed_ms = 29_100_000

    position = {
        "base_asset": "BLUR",
        "qty": 100.0,
        "opened_at_ms": opened_ms,
        "leg_a": {
            "exchange": "okx",
            "symbol": "BLUR/USDT",
            "market_type": "spot",
            "side": "buy",
            "entry_avg_price": 0.2500,
            "price": 0.2500,
            "entry_fee_usdt": 0.02,
        },
        "leg_b": {
            "exchange": "mexc",
            "symbol": "BLUR/USDT:USDT",
            "market_type": "linear_perpetual",
            "side": "sell",
            "interval_hours": 8,
            "entry_avg_price": 0.2520,
            "price": 0.2520,
            "entry_fee_usdt": 0.02016,
        },
    }

    # Setup mock clients
    mock_okx = MagicMock()
    mock_okx.apiKey = "valid_okx"
    mock_okx.has = {"fetchPositions": False}
    del mock_okx.fetch_positions
    mock_okx.fetch_balance.side_effect = [
        {"total": {"BLUR": 100.0}},
        {"total": {"BLUR": 0.0}},
    ]
    mock_okx.create_order.return_value = {
        "id": "ord_close_a",
        "timestamp": closed_ms,
        "average": 0.2510,
        "filled": 100.0,
        "status": "closed",
        "fee": {"cost": 0.02008, "currency": "USDT"},
    }

    mock_mexc = MagicMock()
    mock_mexc.apiKey = "valid_mexc"
    mock_mexc.has = {"fetchPositions": True, "fetchFundingHistory": True}
    mexc_positions = [{"symbol": "BLUR/USDT:USDT", "contracts": 100.0, "side": "short"}]

    def mexc_create_order(symbol, ord_type, side, amount, price=None, params=None):
        nonlocal mexc_positions
        mexc_positions = []
        return {
            "id": "ord_close_b",
            "timestamp": closed_ms,
            "average": 0.2505,
            "filled": 100.0,
            "status": "closed",
            "fee": {"cost": 0.02004, "currency": "USDT"},
        }

    mock_mexc.fetch_positions.side_effect = lambda symbols=None: list(mexc_positions)
    mock_mexc.create_order.side_effect = mexc_create_order
    mock_mexc.fetch_funding_history.return_value = [
        {"id": "fund_1", "timestamp": 28_800_000, "amount": 0.015},
    ]

    exchanges = {"okx": mock_okx, "mexc": mock_mexc}
    executor = DeltaNeutralExecutor(exchanges=exchanges)

    # 1. Execute unwind_route
    unwind_result = executor.unwind_route(position)
    assert unwind_result["verified_flat"] is True
    assert unwind_result["status"] == "UNWOUND_VERIFIED"
    assert unwind_result.get("unwound_at_ms") == closed_ms

    # At this intermediate stage, funding has not been fetched yet by unwind_route
    assert unwind_result.get("funding_usdt") is None
    assert unwind_result.get("funding_source") == "missing"

    # 2. Finalize position via RiskWatchdog._finalize_position
    mock_db = MockDBStore()
    mock_redis = MagicMock()
    mock_notifier = MagicMock()
    watchdog = RiskWatchdog(
        redis_client=mock_redis,
        exchanges=exchanges,
        notifier=mock_notifier,
        unwind_callback=executor.unwind_route,
        db_store=mock_db,
    )

    success = watchdog._finalize_position(position, unwind_result, close_reason="basis_target_reached")
    assert success is True

    # 3. Verify funding propagation in unwind_result
    assert unwind_result["funding_usdt"] == pytest.approx(0.015)
    assert unwind_result["funding_source"] == "settlement"
    assert unwind_result["fee_status"] == "verified"
    assert unwind_result["fee_source_a"] == "actual"
    assert unwind_result["fee_source_b"] == "actual"
    assert unwind_result["pnl_status"] == "verified"

    # Expected PnL math:
    # Leg A: Buy 0.2500 -> Sell 0.2510 = +0.10 USDT gross
    # Leg B: Sell 0.2520 -> Buy 0.2505 = +0.15 USDT gross
    # Gross realized = +0.25 USDT
    # Total fees = 0.02 (entry A) + 0.02016 (entry B) + 0.02008 (exit A) + 0.02004 (exit B) = 0.08028 USDT
    # Funding = +0.015 USDT
    # Net PnL = 0.25 - 0.08028 + 0.015 = +0.18472 USDT
    assert unwind_result["realized_pnl_usdt"] == pytest.approx(0.25)
    assert unwind_result["fees_usdt"] == pytest.approx(0.08028)
    assert unwind_result["realized_pnl_net_usdt"] == pytest.approx(0.18472)

    # 4. Verify DB persistence
    assert len(mock_db.closed_trades) == 1
    db_trade = mock_db.closed_trades[0]
    assert db_trade["pnl_status"] == "verified"
    assert db_trade["funding_source"] == "settlement"
    assert db_trade["fee_source_a"] == "actual"
    assert db_trade["fee_source_b"] == "actual"
    assert db_trade["net_pnl_usdt"] == pytest.approx(0.18472)

    # 5. Verify realized_pnl_summary aggregates it as VERIFIED
    summary = mock_db.realized_pnl_summary()
    assert summary["trades"] == 1
    assert summary["verified_trades"] == 1
    assert summary["verified_wins"] == 1
    assert summary["verified_losses"] == 0
    assert summary["estimated_trades"] == 0
    assert summary["incomplete_trades"] == 0
    assert summary["verified_net_pnl_usdt"] == pytest.approx(0.18472)
    assert summary["net_pnl_usdt"] == pytest.approx(0.18472)

    # 6. Test Idempotency: Finalize again should not duplicate trade or double-count PnL
    success_dup = watchdog._finalize_position(position, unwind_result, close_reason="retry_duplicate_close")
    assert success_dup is True
    assert len(mock_db.closed_trades) == 1
    summary_dup = mock_db.realized_pnl_summary()
    assert summary_dup["trades"] == 1
    assert summary_dup["verified_trades"] == 1
    assert summary_dup["verified_net_pnl_usdt"] == pytest.approx(0.18472)
