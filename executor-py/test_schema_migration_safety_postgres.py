"""PostgreSQL schema migration idempotency and rollback/retry verification."""

import os
import uuid
from pathlib import Path

import pytest
import psycopg

from db import PostgresStore


@pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL is required")
def test_init_schema_is_idempotent_and_failed_migration_can_be_retried(tmp_path):
    dsn = os.environ["DATABASE_URL"]
    schema = f"migration_test_{uuid.uuid4().hex}"
    conn = psycopg.connect(dsn)
    try:
        conn.execute(f'CREATE SCHEMA "{schema}"')
        conn.execute(f'SET search_path TO "{schema}"')
        conn.commit()
        store = PostgresStore(conn=conn)

        source = Path("../configs/init.sql")
        sql_text = source.read_text(encoding="utf-8")
        broken_script = tmp_path / "init_with_injected_failure.sql"
        broken_script.write_text(sql_text + "\nSELECT 1 / 0;\n", encoding="utf-8")

        with pytest.raises(psycopg.Error):
            store.ensure_schema(str(broken_script))
        conn.rollback()

        # The injected failure must roll back the migration transaction as a unit.
        assert conn.execute(
            "SELECT to_regclass('directional_positions')"
        ).fetchone()[0] is None

        store.ensure_schema(str(source))
        conn.commit()
        store.ensure_schema(str(source))
        conn.commit()

        tables = conn.execute(
            "SELECT to_regclass('directional_positions'), to_regclass('closed_trades')"
        ).fetchone()
        assert all(tables)
        columns = conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = %s AND table_name = 'closed_trades'",
            (schema,),
        ).fetchall()
        assert "unwind_cost_usdt" in {row[0] for row in columns}
    finally:
        try:
            conn.rollback()
            conn.execute("SET search_path TO public")
            conn.commit()
            conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            conn.commit()
        finally:
            conn.close()
