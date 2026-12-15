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



def test_postgres_store_record_closed_trade_idempotency():
    import threading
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
            with self.conn.lock:
                self.conn.executed_queries.append((q, params))
                if "ON CONFLICT" in q and "INSERT INTO closed_trades" in q:
                    base_asset = params[0]
                    opened_at_ms = params[16]
                    pnl_status = params[14]
                    net_pnl = params[13]
                    existing = next((r for r in self.conn.rows if r["base_asset"] == base_asset and r["opened_at_ms"] == opened_at_ms), None)
                    if existing:
                        existing["pnl_status"] = pnl_status
                        existing["net_pnl_usdt"] = net_pnl
                        return
                    new_id = len(self.conn.rows) + 1
                    self.conn.rows.append({
                        "id": new_id,
                        "base_asset": base_asset,
                        "opened_at_ms": opened_at_ms,
                        "pnl_status": pnl_status,
                        "net_pnl_usdt": net_pnl,
                    })
                    return
                elif "SELECT id FROM closed_trades WHERE base_asset = %s AND opened_at_ms = %s" in q:
                    base_asset, opened_at_ms = params[0], params[1]
                    for r in self.conn.rows:
                        if r["base_asset"] == base_asset and r["opened_at_ms"] == opened_at_ms:
                            self.conn.last_select = (r["id"],)
                            return
                    self.conn.last_select = None
                elif "INSERT INTO closed_trades" in q:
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
                        len(self.conn.rows) - len(v_rows),
                        1.0,
                        0.1,
                        v_net,
                        len(v_rows),
                        0,
                        v_net,
                        len(est_rows),
                        0.0,
                        len(inc_rows),
                        0,
                    )
                elif "FROM closed_trades" in q:
                    pass

        def fetchone(self):
            return self.conn.last_select

        def fetchall(self):
            with self.conn.lock:
                v_rows = [r for r in self.conn.rows if r["pnl_status"] == "verified"]
                if v_rows:
                    return [("verified", len(v_rows), 1.0, 0.1, sum(r["net_pnl_usdt"] for r in v_rows), len(v_rows), 0)]
                return []

    class InMemoryPostgresConn:
        def __init__(self):
            self.lock = threading.Lock()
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


def test_postgres_store_atomic_upsert_concurrency():
    """
    Simulate concurrent executions of record_closed_trade() for the same position.
    In a high-throughput or race condition scenario, atomic ON CONFLICT UPSERT guarantees
    that only one row exists for (base_asset, opened_at_ms) without throwing duplicate key errors.
    """
    import threading
    from db import PostgresStore

    # Reuse the InMemoryPostgresConn from test_postgres_store_record_closed_trade_idempotency
    class InMemoryPostgresCursor:
        def __init__(self, conn):
            self.conn = conn

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, query, params=None):
            q = query.strip()
            with self.conn.lock:
                self.conn.executed_queries.append((q, params))
                if "ON CONFLICT" in q and "INSERT INTO closed_trades" in q:
                    base_asset = params[0]
                    opened_at_ms = params[16]
                    pnl_status = params[14]
                    net_pnl = params[13]
                    existing = next((r for r in self.conn.rows if r["base_asset"] == base_asset and r["opened_at_ms"] == opened_at_ms), None)
                    if existing:
                        existing["pnl_status"] = pnl_status
                        existing["net_pnl_usdt"] = net_pnl
                        return
                    new_id = len(self.conn.rows) + 1
                    self.conn.rows.append({
                        "id": new_id,
                        "base_asset": base_asset,
                        "opened_at_ms": opened_at_ms,
                        "pnl_status": pnl_status,
                        "net_pnl_usdt": net_pnl,
                    })
                    return
                elif "INSERT INTO closed_trades" in q:
                    new_id = len(self.conn.rows) + 1
                    self.conn.rows.append({
                        "id": new_id,
                        "base_asset": params[0],
                        "opened_at_ms": params[16],
                        "pnl_status": params[14],
                        "net_pnl_usdt": params[13],
                    })

    class InMemoryPostgresConn:
        def __init__(self):
            self.lock = threading.Lock()
            self.executed_queries = []
            self.rows = []

        def cursor(self):
            return InMemoryPostgresCursor(self)

    fake_conn = InMemoryPostgresConn()
    store = PostgresStore(conn=fake_conn)

    pos = {
        "base_asset": "SOL",
        "qty": 10.0,
        "opened_at_ms": 30_000_000,
        "leg_a": {"exchange": "okx"},
        "leg_b": {"exchange": "mexc"},
    }
    unwind_res = {"closed_at_ms": 30_500_000}

    errors = []

    def worker(i):
        try:
            pnl = {
                "realized_pnl_usdt": 1.0 + i,
                "fees_usdt": 0.1,
                "net_pnl_usdt": 0.9 + i,
                "pnl_status": "verified",
                "funding_usdt": 0.0,
                "fee_source_a": "actual",
                "fee_source_b": "actual",
                "funding_source": "settlement",
            }
            store.record_closed_trade(pos, unwind_res, pnl, close_reason=f"worker_{i}")
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(errors) == 0
    # Exactly one row must exist for this SOL position!
    sol_rows = [r for r in fake_conn.rows if r["base_asset"] == "SOL"]
    assert len(sol_rows) == 1
    assert sol_rows[0]["opened_at_ms"] == 30_000_000


def test_postgres_store_upsert_failure_raises_on_postgres():
    """
    On a PostgreSQL connection (is_postgres = True), if atomic UPSERT fails
    (e.g. database error or schema constraint failure), record_closed_trade()
    MUST raise the exception and NOT silently degrade into non-atomic SELECT-then-UPDATE/INSERT.
    """
    from db import PostgresStore

    class FailingPostgresCursor:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def execute(self, query, params=None):
            if "ON CONFLICT" in query:
                raise RuntimeError("simulated PostgreSQL syntax/constraint failure")

    class FakePsycopgConnection:
        __module__ = "psycopg.connection"

        def cursor(self):
            return FailingPostgresCursor()

    real_pg_like_conn = FakePsycopgConnection()
    store = PostgresStore(conn=real_pg_like_conn)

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

    with pytest.raises(RuntimeError, match="simulated PostgreSQL syntax/constraint failure"):
        store.record_closed_trade(pos, unwind_res, pnl, close_reason="error_test")

