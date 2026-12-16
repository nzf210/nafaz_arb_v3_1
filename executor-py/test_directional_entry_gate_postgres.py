"""PostgreSQL integration coverage for the durable entry-gate history query."""

import os
import time
import uuid

import pytest

from db import PostgresStore


@pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL is required")
def test_entry_gate_state_reads_real_close_and_open_history():
    store = PostgresStore(dsn=os.environ["DATABASE_URL"])
    store.ensure_schema("../configs/init.sql")
    base = f"CI{uuid.uuid4().hex[:8].upper()}"
    now_ms = int(time.time() * 1000)
    closed_id = f"ci-gate-closed-{uuid.uuid4()}"
    open_id = f"ci-gate-open-{uuid.uuid4()}"

    def _position(position_id, status, symbol):
        return {
            "position_id": position_id,
            "risk_group_id": position_id,
            "strategy_type": "FUTURES_SHORT",
            "exchange": "okx",
            "market_type": "linear_perpetual",
            "symbol": symbol,
            "side": "SHORT",
            "status": status,
            "risk_budget_usdt": 1.0,
            "quantity": 1.0,
        }

    try:
        assert store.create_directional_position(
            _position(closed_id, "RISK_APPROVED", f"{base}/USDT:USDT")
        )
        assert store.update_directional_position(closed_id, {
            "status": "CLOSED",
            "closed_at_ms": now_ms,
            "exit_reason": "emergency_close_verified",
        })
        assert store.create_directional_position(
            _position(open_id, "RISK_APPROVED", f"{base}/USDT:USDT")
        )

        day_start_ms = now_ms - (now_ms % 86_400_000)
        state = store.directional_entry_gate_state(
            base, day_start_ms, 3, now_ms - 14_400_000
        )

        assert state["open_positions"] >= 1
        assert state["entries_today"] >= 2
        assert state["last_entry_ms"] >= now_ms - 600_000
        assert state["last_close_ms"] == now_ms
        assert state["last_close_reason"] == "emergency_close_verified"
        assert state["consecutive_emergency_exits"] >= 1
    finally:
        conn = store._get_conn()
        if conn is not None:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM directional_positions WHERE position_id = ANY(%s)",
                    ([closed_id, open_id],),
                )
