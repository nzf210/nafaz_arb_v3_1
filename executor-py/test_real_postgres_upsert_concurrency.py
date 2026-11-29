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

import urllib.parse
from typing import Optional, Tuple

# Add executor-py directory to path
sys.path.insert(0, os.path.dirname(__file__))

import psycopg
from db import PostgresStore


def get_isolated_test_target(base_dsn: Optional[str] = None) -> Tuple[str, Optional[str]]:
    """
    Resolves an isolated database DSN or isolated schema name for testing.
    Priority:
    1. Explicit TEST_DATABASE_URL environment variable if set.
    2. Attempt to create and use a dedicated test database (e.g. nafaz_test_concurrency).
    3. If database creation is restricted by user permissions, fall back to an isolated schema.
    """
    test_dsn_env = os.getenv("TEST_DATABASE_URL")
    if test_dsn_env:
        return test_dsn_env, None

    dsn = base_dsn or os.getenv(
        "DATABASE_URL",
        "postgresql://postgres:postgres@localhost:5432/nafaz"
    )

    parsed = urllib.parse.urlparse(dsn)
    if parsed.path and parsed.path != "/":
        db_name = parsed.path.lstrip("/")
        if "test" in db_name.lower():
            return dsn, None

        test_db_name = "nafaz_test_concurrency"
        try:
            with psycopg.connect(dsn, autocommit=True) as admin_conn:
                with admin_conn.cursor() as cur:
                    cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (test_db_name,))
                    if not cur.fetchone():
                        cur.execute(f'CREATE DATABASE "{test_db_name}"')
            test_dsn = urllib.parse.urlunparse(parsed._replace(path=f"/{test_db_name}"))
            print(f"Using isolated test database: {test_db_name}")
            return test_dsn, None
        except Exception as exc:
            schema_name = "nafaz_test_concurrency_schema"
            print(f"Notice: Dedicated test DB creation skipped ({exc}); using isolated test schema '{schema_name}'.")
            return dsn, schema_name

    return dsn, None


def ensure_schema(conn, schema: Optional[str] = None):
    """Ensure database schema is initialized inside the isolated test environment."""
    with conn.cursor() as cur:
        if schema:
            cur.execute(f"CREATE SCHEMA IF NOT EXISTS {schema};")
            cur.execute(f"SET search_path TO {schema};")

    sql_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "configs", "init.sql")
    if os.path.exists(sql_path):
        with open(sql_path, "r", encoding="utf-8") as f:
            sql_content = f.read()
        with conn.cursor() as cur:
            if schema:
                cur.execute(f"SET search_path TO {schema};")
            cur.execute(sql_content)
        print(f"Schema verified and initialized from configs/init.sql (schema={schema or 'public'}).")
    else:
        # Fallback inline DDL if configs/init.sql is not found in expected relative path
        with conn.cursor() as cur:
            if schema:
                cur.execute(f"SET search_path TO {schema};")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS closed_trades (
                    id BIGSERIAL PRIMARY KEY,
                    base_asset TEXT NOT NULL,
                    profile_id TEXT,
                    qty DOUBLE PRECISION NOT NULL DEFAULT 0,
                    leg_a_exchange TEXT,
                    leg_b_exchange TEXT,
                    entry_price_a DOUBLE PRECISION,
                    entry_price_b DOUBLE PRECISION,
                    exit_price_a DOUBLE PRECISION,
                    exit_price_b DOUBLE PRECISION,
                    closed_qty_a DOUBLE PRECISION NOT NULL DEFAULT 0,
                    closed_qty_b DOUBLE PRECISION NOT NULL DEFAULT 0,
                    realized_pnl_usdt DOUBLE PRECISION,
                    fees_usdt DOUBLE PRECISION,
                    net_pnl_usdt DOUBLE PRECISION,
                    pnl_status TEXT NOT NULL DEFAULT 'unavailable',
                    close_reason TEXT,
                    opened_at_ms BIGINT,
                    closed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    funding_usdt DOUBLE PRECISION,
                    entry_fees_usdt DOUBLE PRECISION,
                    exit_fees_usdt DOUBLE PRECISION,
                    fee_source_a TEXT DEFAULT 'missing',
                    fee_source_b TEXT DEFAULT 'missing',
                    funding_source TEXT DEFAULT 'missing',
                    unwind_cost_usdt DOUBLE PRECISION DEFAULT 0.0
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_closed_trades_asset_opened
                ON closed_trades (base_asset, opened_at_ms) WHERE opened_at_ms IS NOT NULL;
            """)
        print(f"Schema verified and initialized with inline DDL fallback (schema={schema or 'public'}).")


def run_concurrency_test(num_workers: int = 10, dsn: str = None) -> bool:
    target_dsn, test_schema = get_isolated_test_target(dsn)

    print(f"Targeting PostgreSQL at: {target_dsn.split('@')[-1] if '@' in target_dsn else target_dsn} (isolated schema: {test_schema or 'none'})")

    conn_kwargs = {"autocommit": True}
    if test_schema:
        conn_kwargs["options"] = f"-c search_path={test_schema}"

    # Verify connection & ensure schema in isolated context
    try:
        with psycopg.connect(target_dsn, **conn_kwargs) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT version();")
                pg_version = cur.fetchone()[0]
                print(f"Connected successfully to: {pg_version}")
            ensure_schema(conn, schema=test_schema)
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
        """Each worker opens its own separate, independent PostgreSQL connection into isolated context."""
        try:
            with psycopg.connect(target_dsn, **conn_kwargs) as worker_conn:
                worker_store = PostgresStore(dsn=target_dsn, conn=worker_conn)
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
    with psycopg.connect(target_dsn, **conn_kwargs) as conn:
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
            if test_schema:
                cur.execute(f"DROP SCHEMA IF EXISTS {test_schema} CASCADE")
                print(f"Cleaned up isolated test schema {test_schema}.")

    return True


if __name__ == "__main__":
    workers = int(sys.argv[1]) if len(sys.argv) > 1 else 10
    success = run_concurrency_test(num_workers=workers)
    sys.exit(0 if success else 1)
