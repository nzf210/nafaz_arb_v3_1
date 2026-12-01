"""Integration coverage for durable, concurrent signal claims in PostgreSQL."""

import os
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from db import PostgresStore


@pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL is required")
def test_postgres_signal_claim_allows_exactly_one_concurrent_winner():
    dsn = os.environ["DATABASE_URL"]
    signal_id = f"ci-idempotency-{uuid.uuid4()}"
    signal = {
        "signal_id": signal_id,
        "profile_id": "ci",
        "route_type": "test",
        "base_asset": "CI",
        "target_notional_usdt": 1.0,
    }

    setup_store = PostgresStore(dsn=dsn)
    setup_store.ensure_schema("../configs/init.sql")

    def claim_once(_):
        return PostgresStore(dsn=dsn).claim_signal(signal)

    try:
        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(claim_once, range(24)))
        assert results.count(True) == 1
        assert results.count(False) == 23
    finally:
        conn = setup_store._get_conn()
        if conn is not None:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM signal_audit WHERE signal_id = %s", (signal_id,))
