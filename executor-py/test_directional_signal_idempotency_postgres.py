"""PostgreSQL uniqueness test for concurrent directional signal claims."""

import os
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from db import PostgresStore


@pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL is required")
def test_concurrent_claims_for_one_directional_signal_have_one_winner():
    dsn = os.environ["DATABASE_URL"]
    PostgresStore(dsn=dsn).ensure_schema("../configs/init.sql")
    signal_id = f"directional-idempotency-{uuid.uuid4()}"
    signal = {
        "signal_id": signal_id,
        "profile_id": "directional_v1",
        "route_type": "spot",
        "base_asset": "BTC",
        "target_notional_usdt": 25.0,
        "symbol": "BTC/USDT",
    }
    try:
        def claim(_):
            return PostgresStore(dsn=dsn).claim_signal(signal)

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(claim, range(8)))
        assert results.count(True) == 1
        assert results.count(False) == 7
    finally:
        store = PostgresStore(dsn=dsn)
        conn = store._get_conn()
        if conn is not None:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM signal_audit WHERE signal_id = %s", (signal_id,))
