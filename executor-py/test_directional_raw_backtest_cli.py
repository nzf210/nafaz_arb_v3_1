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
    ]
    with pytest.raises(ValueError, match="--funding-csv is required"):
        cli.main(args)
