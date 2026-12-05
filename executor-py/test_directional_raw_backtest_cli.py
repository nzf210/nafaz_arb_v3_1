import csv

import pytest

import directional_raw_backtest_cli as cli


def _write(path, fieldnames, rows):
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def test_read_ohlcv_csv_requires_complete_schema_and_values(tmp_path):
    path = tmp_path / "candles.csv"
    _write(path, ["timestamp_ms", "open", "high", "low", "close", "volume"], [
        {"timestamp_ms": 1_728_000_000_000, "open": 100, "high": 101,
         "low": 99, "close": 100.5, "volume": 12},
    ])

    assert cli._read_ohlcv_csv(str(path)) == [
        [1_728_000_000_000, 100.0, 101.0, 99.0, 100.5, 12.0]
    ]


def test_read_ohlcv_csv_rejects_missing_columns_and_empty_file(tmp_path):
    incomplete = tmp_path / "incomplete.csv"
    _write(incomplete, ["timestamp_ms", "open"], [
        {"timestamp_ms": 1, "open": 100},
    ])
    with pytest.raises(ValueError, match="CSV columns"):
        cli._read_ohlcv_csv(str(incomplete))

    empty = tmp_path / "empty.csv"
    _write(empty, ["timestamp_ms", "open", "high", "low", "close", "volume"], [])
    with pytest.raises(ValueError, match="no OHLCV rows"):
        cli._read_ohlcv_csv(str(empty))


def test_read_funding_csv_rejects_duplicate_timestamps(tmp_path):
    path = tmp_path / "funding.csv"
    _write(path, ["timestamp_ms", "funding_rate_pct"], [
        {"timestamp_ms": 1_728_000_000_000, "funding_rate_pct": 0.01},
        {"timestamp_ms": 1_728_000_000_000, "funding_rate_pct": 0.02},
    ])
    with pytest.raises(ValueError, match="duplicate funding timestamp"):
        cli._read_funding_csv(str(path))


def test_raw_cli_requires_funding_csv_for_perpetual():
    args = [
        "--symbol", "BTC/USDT:USDT", "--market-type", "linear_perpetual",
        "--ohlcv-4h", "4h.csv", "--ohlcv-1h", "1h.csv", "--ohlcv-15m", "15m.csv",
        "--ema-fast-period", "5", "--ema-slow-period", "10",
        "--adx-period", "3", "--atr-period", "3", "--slope-lookback", "2",
        "--volume-lookback", "3", "--minimum-volume-ratio-15m", "1",
        "--stop-buffer-atr", "0.5", "--cost-per-unit-usdt", "0.1",
        "--minimum-net-reward-risk", "0.1",
        "--adx-sideways-max", "10", "--adx-weak-min", "15",
        "--adx-strong-min", "25", "--atr-pct-extreme-min", "10",
        "--initial-equity-usdt", "1000", "--risk-pct", "0.01",
        "--max-trade-risk-usdt", "10", "--max-daily-loss-usdt", "10",
        "--fee-pct-per-side", "0.1", "--slippage-pct-per-side", "0.05",
        "--funding-buffer-pct", "0", "--quantity-step", "0.001",
        "--minimum-quantity", "0.001", "--minimum-notional-usdt", "5",
        "--trailing-buffer-atr", "0.5",
    ]
    with pytest.raises(ValueError, match="--funding-csv is required"):
        cli.main(args)


def test_raw_cli_writes_machine_readable_report(tmp_path, monkeypatch):
    import json

    for filename in ("4h.csv", "1h.csv", "15m.csv"):
        (tmp_path / filename).write_text("fixture", encoding="utf-8")
    output = tmp_path / "report.json"
    monkeypatch.setattr(cli, "_read_ohlcv_csv", lambda _path: [
        [1_728_000_000_000, 100.0, 101.0, 99.0, 100.5, 10.0]
    ])
    monkeypatch.setattr(cli, "build_raw_candle_replay", lambda **_kwargs: ([], []))

    args = [
        "--symbol", "BTC/USDT", "--market-type", "spot",
        "--ohlcv-4h", str(tmp_path / "4h.csv"),
        "--ohlcv-1h", str(tmp_path / "1h.csv"),
        "--ohlcv-15m", str(tmp_path / "15m.csv"),
        "--ema-fast-period", "5", "--ema-slow-period", "10",
        "--adx-period", "3", "--atr-period", "3", "--slope-lookback", "2",
        "--volume-lookback", "3", "--minimum-volume-ratio-15m", "1",
        "--stop-buffer-atr", "0.5", "--cost-per-unit-usdt", "0.1",
        "--minimum-net-reward-risk", "0.1",
        "--adx-sideways-max", "10", "--adx-weak-min", "15",
        "--adx-strong-min", "25", "--atr-pct-extreme-min", "10",
        "--initial-equity-usdt", "1000", "--risk-pct", "0.01",
        "--max-trade-risk-usdt", "10", "--max-daily-loss-usdt", "10",
        "--fee-pct-per-side", "0.1", "--slippage-pct-per-side", "0.05",
        "--funding-buffer-pct", "0", "--quantity-step", "0.001",
        "--minimum-quantity", "0.001", "--minimum-notional-usdt", "5",
        "--trailing-buffer-atr", "0.5", "--output", str(output),
    ]

    assert cli.main(args) == 0
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["mode"] == "raw_ohlcv_production_evaluator_replay"
    assert report["generated_signal_count"] == 0
    assert report["input_bar_counts"] == {"4h": 1, "1h": 1, "15m": 1}
