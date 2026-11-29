"""
Real PostgreSQL multi-connection atomic UPSERT concurrency verification.
This script tests true database-level concurrency (multiple real psycopg connections)
against PostgreSQL 16 to verify:
1. Atomic ON CONFLICT (base_asset, opened_at_ms) WHERE opened_at_ms IS NOT NULL DO UPDATE SET ...
2. No duplicate key errors or deadlocks across independent concurrent database clients
3. Exactly one persistent row exists for (base_asset, opened_at_ms)
"""

import concurrent.futures
import os
import sys
import time
import uuid

# Add executor-py directory to path
sys.path.insert(0, os.path.dirname(__file__))

import psycopg
from db import PostgresStore


def run_concurrency_test(num_workers: int = 10, dsn: str = None) -> bool:
    dsn = dsn or os.getenv(
        "DATABASE_URL",
        "postgresql://postgres:postgres@localhost:5432/nafaz"
    )

    print(f"Connecting to real PostgreSQL at: {dsn.split('@')[-1] if '@' in dsn else dsn}")

    # Verify connection
    try:
        with psycopg.connect(dsn, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT version();")
                pg_version = cur.fetchone()[0]
                print(f"Connected successfully to: {pg_version}")
    except Exception as exc:
        print(f"ERROR: Cannot connect to PostgreSQL: {exc}")
        return False

    test_asset = f"TEST_CONCURRENCY_{uuid.uuid4().hex[:6].upper()}"
    test_opened_at_ms = int(time.time() * 1000)

    pos = {
        "base_asset": test_asset,
        "qty": 1.0,
        "opened_at_ms": test_opened_at_ms,
        "leg_a": {"exchange": "okx"},
        "leg_b": {"exchange": "mexc"},
    }
    unwind_res = {"closed_at_ms": test_opened_at_ms + 60_000}

    results = []
    errors = []

    def worker_task(worker_id: int):
        """Each worker opens its own separate, independent PostgreSQL connection."""
        try:
            with psycopg.connect(dsn, autocommit=True) as worker_conn:
                worker_store = PostgresStore(dsn=dsn, conn=worker_conn)
                pnl = {
                    "realized_pnl_usdt": 1.0 + worker_id * 0.1,
                    "fees_usdt": 0.05,
                    "net_pnl_usdt": 0.95 + worker_id * 0.1,
                    "pnl_status": "verified",
                    "funding_usdt": 0.0,
                    "fee_source_a": "actual",
                    "fee_source_b": "actual",
                    "funding_source": "settlement",
                }
                worker_store.record_closed_trade(
                    pos, unwind_res, pnl, close_reason=f"concurrency_worker_{worker_id}"
                )
                return worker_id
        except Exception as e:
            return e

    print(f"Launching {num_workers} concurrent workers with independent database connections...")
    start_t = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=num_workers) as executor:
        futures = [executor.submit(worker_task, i) for i in range(num_workers)]
        for f in concurrent.futures.as_completed(futures):
            res = f.result()
            if isinstance(res, Exception):
                errors.append(res)
            else:
                results.append(res)
    elapsed = time.time() - start_t
    print(f"Execution finished in {elapsed:.3f}s. Completed: {len(results)}, Errors: {len(errors)}")

    if errors:
        print(f"FAILED: Concurrency test encountered errors: {errors}")
        return False

    # Verify rows in PostgreSQL
    with psycopg.connect(dsn, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*), MIN(net_pnl_usdt), MAX(net_pnl_usdt), pnl_status "
                "FROM closed_trades WHERE base_asset = %s AND opened_at_ms = %s "
                "GROUP BY pnl_status",
                (test_asset, test_opened_at_ms),
            )
            rows = cur.fetchall()

            print(f"PostgreSQL verification query results: {rows}")

            if len(rows) != 1:
                print(f"FAILED: Expected exactly 1 row group, found {len(rows)}")
                return False

            count, min_pnl, max_pnl, pnl_status = rows[0]
            if count != 1:
                print(f"FAILED: Expected count == 1, got {count} (Duplicate rows created!)")
                return False

            print(f"SUCCESS: Exactly 1 row created for {test_asset} under concurrent writes.")
            print(f"Row values: pnl_status={pnl_status}, net_pnl_usdt={min_pnl}")

            # Cleanup test record
            cur.execute("DELETE FROM closed_trades WHERE base_asset = %s", (test_asset,))
            print(f"Cleaned up test asset {test_asset}.")

    return True


if __name__ == "__main__":
    workers = int(sys.argv[1]) if len(sys.argv) > 1 else 10
    success = run_concurrency_test(num_workers=workers)
    sys.exit(0 if success else 1)
