"""Concurrent PostgreSQL reservations enforce shared group risk and USD 50 portfolio cap."""

import os
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from db import PostgresStore


@pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL is required")
def test_directional_budget_reservations_are_atomic_across_venues():
    dsn = os.environ["DATABASE_URL"]
    store = PostgresStore(dsn=dsn)
    store.ensure_schema("../configs/init.sql")
    group_id = f"ci-risk-group-{uuid.uuid4()}"
    position_ids = [f"ci-risk-position-{uuid.uuid4()}" for _ in range(6)]

    for position_id in position_ids:
        assert store.create_directional_position({
            "position_id": position_id,
            "risk_group_id": group_id,
            "strategy_type": "FUTURES_SHORT",
            "exchange": "mexc",
            "market_type": "linear_perpetual",
            "symbol": "BTC/USDT:USDT",
            "side": "SHORT",
            "status": "RISK_APPROVED",
            "risk_budget_usdt": 1.0,
        })

    def reserve(position_id):
        return PostgresStore(dsn=dsn).reserve_directional_budget(
            position_id, group_id, 1.0, 0.2, 10.0
        )

    try:
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(reserve, position_ids))
        assert results.count(True) == 5
        assert results.count(False) == 1
        winner = position_ids[results.index(True)]
        assert store.reserve_directional_budget(winner, group_id, 1.0, 0.2, 10.0) is False
        state = store.directional_budget_state(group_id)
        assert state["reserved_risk_usdt"] == pytest.approx(1.0)
        assert state["allocation_cap_usdt"] == pytest.approx(50.0)
        assert state["allocated_notional_usdt"] == pytest.approx(50.0)
    finally:
        for position_id in position_ids:
            store.release_directional_budget(position_id)
        conn = store._get_conn()
        if conn is not None:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM directional_risk_reservations WHERE position_id = ANY(%s)",
                    (position_ids,),
                )
                cur.execute(
                    "DELETE FROM directional_allocation_reservations WHERE position_id = ANY(%s)",
                    (position_ids,),
                )
                cur.execute(
                    "DELETE FROM directional_positions WHERE position_id = ANY(%s)",
                    (position_ids,),
                )
                cur.execute("DELETE FROM directional_risk_groups WHERE risk_group_id = %s", (group_id,))
