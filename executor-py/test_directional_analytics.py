from directional_analytics import (
    json_safe_summary, normalize_closed_position, summarize_directional_performance,
)


def test_analytics_uses_only_verified_rows_for_headline_metrics():
    rows = [
        {
            "position_id": "a", "symbol": "BTC/USDT", "side": "LONG",
            "pnl_status": "VERIFIED", "net_pnl_usdt": 10.0,
            "gross_pnl_usdt": 11.0, "fees_usdt": 1.0, "funding_usdt": 0.0,
            "exit_reason": "tp2", "closed_at_ms": 100,
        },
        {
            "position_id": "b", "symbol": "ETH/USDT", "side": "SHORT",
            "pnl_status": "VERIFIED", "net_pnl_usdt": -5.0,
            "gross_pnl_usdt": -4.0, "fees_usdt": 1.0, "funding_usdt": 0.0,
            "exit_reason": "stop_loss", "closed_at_ms": 200,
        },
        {
            "position_id": "c", "symbol": "SOL/USDT", "side": "LONG",
            "pnl_status": "ESTIMATED", "net_pnl_usdt": 99.0,
            "gross_pnl_usdt": 100.0, "fees_usdt": 1.0,
            "exit_reason": "emergency", "closed_at_ms": 300,
        },
        {
            "position_id": "d", "symbol": "XRP/USDT", "side": "LONG",
            "pnl_status": "INCOMPLETE", "exit_reason": "emergency",
        },
    ]
    summary = summarize_directional_performance(rows)
    verified = summary["verified"]
    assert verified["trades"] == 2
    assert verified["wins"] == 1 and verified["losses"] == 1
    assert verified["net_pnl_usdt"] == 5.0
    assert verified["fees_usdt"] == 2.0
    assert verified["profit_factor"] == 2.0
    assert verified["expectancy_usdt"] == 2.5
    assert verified["max_drawdown_pct"] == 50.0
    assert summary["estimated"]["trades"] == 1
    assert summary["estimated"]["net_pnl_usdt"] == 99.0
    assert summary["incomplete"]["trades"] == 1
    assert summary["incomplete"]["rows_missing_pnl"] == 1
    assert summary["verified_exit_reasons"] == {"stop_loss": 1, "tp2": 1}
    assert summary["verified_by_side"]["LONG"]["net_pnl_usdt"] == 10.0


def test_normalize_raw_position_charges_legacy_entry_fee_once():
    legacy = normalize_closed_position({
        "position_id": "legacy", "symbol": "BTC/USDT", "side": "LONG",
        "status": "CLOSED", "pnl_status": "VERIFIED",
        "realized_pnl_usdt": 9.0, "entry_fee_usdt": 1.0,
        "exit_fee_usdt": 1.0, "funding_usdt": 0.5,
        "entry_fee_in_realized": False,
    })
    assert legacy["net_pnl_usdt"] == 8.0
    assert legacy["gross_pnl_usdt"] == 9.5
    current = normalize_closed_position({
        "position_id": "current", "symbol": "BTC/USDT", "side": "LONG",
        "status": "CLOSED", "pnl_status": "VERIFIED",
        "realized_pnl_usdt": 8.0, "entry_fee_usdt": 1.0,
        "exit_fee_usdt": 1.0, "funding_usdt": 0.5,
        "entry_fee_in_realized": True,
    })
    assert current["net_pnl_usdt"] == 8.0
    assert current["gross_pnl_usdt"] == 9.5


def test_json_safe_summary_replaces_infinite_profit_factor():
    summary = summarize_directional_performance([{
        "position_id": "a", "symbol": "BTC/USDT", "side": "LONG",
        "pnl_status": "VERIFIED", "net_pnl_usdt": 2.0,
        "gross_pnl_usdt": 3.0, "fees_usdt": 1.0,
    }])
    assert summary["verified"]["profit_factor"] == float("inf")
    safe = json_safe_summary(summary)
    assert safe["verified"]["profit_factor"] is None
