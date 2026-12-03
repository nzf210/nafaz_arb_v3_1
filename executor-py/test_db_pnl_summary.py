from db import PostgresStore


class SummaryCursor:
    def __init__(self, row):
        self.row = row
        self.query = ""

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, query, params=None):
        self.query = query

    def fetchone(self):
        return self.row


class SummaryConnection:
    closed = False

    def __init__(self, row):
        self.cur = SummaryCursor(row)

    def cursor(self):
        return self.cur


def test_realized_pnl_summary_exposes_component_reconciliation_and_counts_null_status():
    row = (
        12,  # all trades
        5,   # verified
        2.0, # verified gross
        0.8, # verified fees
        1.7, # verified net
        3,   # wins
        2,   # losses
        0.4, # 24h net
        2,   # estimated count
        0.3, # estimated net
        5,   # incomplete count, including NULL status
        0.5, # verified funding
        1,   # verified rows with missing components
        1,   # verified arithmetic mismatches
        0.1, # net component delta
    )
    conn = SummaryConnection(row)
    summary = PostgresStore(conn=conn).realized_pnl_summary()

    assert "COALESCE(pnl_status, '') NOT IN ('verified', 'estimated')" in conn.cur.query
    assert summary["verified_funding_usdt"] == 0.5
    assert summary["verified_incomplete_component_trades"] == 1
    assert summary["verified_pnl_mismatch_trades"] == 1
    assert summary["verified_component_delta_usdt"] == 0.1
    assert summary["incomplete_trades"] == 5
    # Legacy aggregate keys remain strictly verified-only.
    assert summary["net_pnl_usdt"] == 1.7
