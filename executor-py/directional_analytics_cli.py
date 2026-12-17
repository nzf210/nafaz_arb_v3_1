"""CLI for verified Directional v1 performance analytics."""

import argparse
import json
import os
from pathlib import Path
from typing import Sequence

from db import PostgresStore
from directional_analytics import json_safe_summary, summarize_directional_performance


def _load_rows(input_path: str):
    rows = json.loads(Path(input_path).read_text(encoding="utf-8"))
    if not isinstance(rows, list):
        raise ValueError("input JSON must contain a list of closed position rows")
    return rows


def main(argv: Sequence[str] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Summarize verified closed Directional v1 PnL and costs"
    )
    parser.add_argument(
        "--input", help="Optional JSON file of rows instead of reading DATABASE_URL"
    )
    parser.add_argument("--limit", type=int, default=10000)
    args = parser.parse_args(argv)
    if args.limit < 1:
        raise ValueError("limit must be >= 1")
    if args.input:
        rows = _load_rows(args.input)
    else:
        dsn = os.getenv("DATABASE_URL", "")
        if not dsn:
            raise ValueError("DATABASE_URL is required when --input is not supplied")
        rows = PostgresStore(dsn=dsn).list_directional_analytics_rows(args.limit)
    summary = json_safe_summary(summarize_directional_performance(rows))
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
