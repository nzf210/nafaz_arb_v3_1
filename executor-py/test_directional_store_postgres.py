"""PostgreSQL integration tests for directional position, order, and event persistence."""

import os
import uuid

import pytest

from db import PostgresStore


@pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL is required")
def test_directional_parent_child_positions_events_and_orders_persist():
    store = PostgresStore(dsn=os.environ["DATABASE_URL"])
    store.ensure_schema("../configs/init.sql")
    root_id = f"dir-parent-{uuid.uuid4()}"
    child_id = f"dir-child-{uuid.uuid4()}"
    cancelled_id = f"dir-cancelled-{uuid.uuid4()}"
    signal_id = f"directional-v1-{uuid.uuid4()}"
    risk_group_id = root_id

    parent = {
        "position_id": root_id,
        "risk_group_id": risk_group_id,
        "strategy_type": "SPOT_LONG",
        "exchange": "okx",
        "market_type": "spot",
        "symbol": "BTC/USDT",
        "side": "LONG",
        "status": "PROTECTION_PENDING",
        "risk_budget_usdt": 0.5,
        "quantity": 0.001,
        "notional_usdt": 50,
        "entry_price": 50000,
        "initial_sl": 49000,
        "current_sl": 49000,
        "regime_4h_snapshot": {"regime": "BULLISH_STRONG"},
    }
    child = {
        "position_id": child_id,
        "parent_position_id": root_id,
        "risk_group_id": risk_group_id,
        "strategy_type": "FUTURES_SHORT",
        "exchange": "mexc",
        "market_type": "linear_perpetual",
        "symbol": "BTC/USDT:USDT",
        "side": "SHORT",
        "status": "PROTECTION_PENDING",
        "risk_budget_usdt": 0.5,
        "quantity": 0.001,
        "notional_usdt": 50,
    }

    try:
        assert store.claim_signal({
            "signal_id": signal_id, "profile_id": "directional_v1",
            "route_type": "spot", "base_asset": "BTC",
            "target_notional_usdt": 50, "symbol": "BTC/USDT",
        }) is True
        assert store.claim_signal({
            "signal_id": signal_id, "profile_id": "directional_v1",
            "route_type": "spot", "base_asset": "BTC",
            "target_notional_usdt": 50, "symbol": "BTC/USDT",
        }) is False
        store.record_signal_outcome(
            {"signal_id": signal_id, "profile_id": "directional_v1",
             "route_type": "spot", "base_asset": "BTC", "target_notional_usdt": 50},
            {"status": "PROTECTED", "reason": "test", "effective_notional_usdt": 50},
        )
        assert store.create_directional_position(parent) is True
        assert store.create_directional_position(child) is True
        assert store.create_directional_position({
            "position_id": cancelled_id,
            "risk_group_id": cancelled_id,
            "strategy_type": "SPOT_LONG",
            "exchange": "okx",
            "market_type": "spot",
            "symbol": "ETH/USDT",
            "side": "LONG",
            "status": "RISK_APPROVED",
            "risk_budget_usdt": 0.1,
        }) is True
        assert store.update_directional_position(cancelled_id, {"status": "CANCELLED"}) is True
        assert all(
            item["position_id"] != cancelled_id
            for item in store.load_open_directional_positions()
        )
        assert store.record_directional_event(root_id, "POSITION_CREATED", {"source": "ci"})
        assert store.record_directional_feature_snapshot(root_id, {
            "schema_version": 1, "symbol": "BTC/USDT", "exchange": "okx",
        })
        assert any(
            item["position_id"] == root_id
            for item in store.list_directional_feature_snapshots()
        )
        assert isinstance(store.list_directional_analytics_rows(), list)
        assert store.upsert_directional_order({
            "position_id": root_id,
            "exchange": "okx",
            "exchange_order_id": f"stop-{uuid.uuid4()}",
            "order_role": "STOP_LOSS",
            "side": "sell",
            "order_type": "stop_market",
            "requested_qty": 0.001,
            "filled_qty": 0,
            "reduce_only": True,
            "trigger_price": 49000,
            "status": "open",
            "raw_response": {"status": "live"},
        })
        assert store.update_directional_position(
            root_id,
            {"status": "PROTECTED", "protection_status": "VERIFIED", "exchange_stop_order_id": "stop-ci"},
        )
        open_positions = store.load_open_directional_positions()
        found = {item["position_id"]: item for item in open_positions}
        assert root_id in found and child_id in found
        assert found[root_id]["protection_status"] == "VERIFIED"
    finally:
        conn = store._get_conn()
        if conn is not None:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM directional_feature_snapshots WHERE position_id IN (%s, %s)", (root_id, child_id))
                cur.execute("DELETE FROM directional_orders WHERE position_id IN (%s, %s)", (root_id, child_id))
                cur.execute("DELETE FROM directional_position_events WHERE position_id IN (%s, %s)", (root_id, child_id))
                cur.execute("DELETE FROM directional_positions WHERE position_id = %s", (child_id,))
                cur.execute("DELETE FROM directional_positions WHERE position_id = %s", (root_id,))
                cur.execute("DELETE FROM directional_positions WHERE position_id = %s", (cancelled_id,))
                cur.execute("DELETE FROM signal_audit WHERE signal_id = %s", (signal_id,))
