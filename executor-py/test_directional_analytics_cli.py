import json

from directional_analytics_cli import main


def test_analytics_cli_reads_json_rows_and_emits_safe_summary(tmp_path, capsys):
    source = tmp_path / "rows.json"
    source.write_text(json.dumps([
        {
            "position_id": "p1", "symbol": "BTC/USDT", "side": "LONG",
            "pnl_status": "VERIFIED", "realized_pnl_usdt": 10.0,
            "entry_fee_usdt": 1.0, "exit_fee_usdt": 1.0,
            "entry_fee_in_realized": True, "exit_reason": "tp2",
        },
        {
            "position_id": "p2", "symbol": "ETH/USDT", "side": "SHORT",
            "pnl_status": "INCOMPLETE", "exit_reason": "emergency",
        },
    ]), encoding="utf-8")
    assert main(["--input", str(source)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["verified"]["trades"] == 1
    assert payload["verified"]["profit_factor"] is None
    assert payload["incomplete"]["trades"] == 1
