# Directional v1 — Verified analytics and entry feature snapshots

This document covers the research and measurement layer added around the live
directional stack. None of these features change order sizing, entry gating, or
exit policy; they are read-only analytics and best-effort telemetry.

## Verified-first performance analytics

`executor-py/directional_analytics.py` summarizes closed directional positions.
Headline metrics use only rows whose `pnl_status` is `VERIFIED`:

- trade count, wins/losses/breakeven, win rate;
- net/gross PnL, fees, funding, expectancy;
- profit factor, average win/loss;
- max drawdown in USDT and percent (relative to the running positive equity
  peak);
- exit-reason counts and per-symbol / per-side breakdowns.

Rows with `ESTIMATED` or `INCOMPLETE` PnL are counted in separate buckets and
never inflate verified performance. Both raw `directional_positions` rows
(`realized_pnl_usdt` + fee/funding flags) and the derived rows returned by
`list_directional_closed_positions()` are accepted; the entry fee is charged
exactly once using `entry_fee_in_realized`.

CLI usage from `executor-py`:

```bash
# Read directly from the configured database
DATABASE_URL=postgresql://... python3 directional_analytics_cli.py --limit 10000

# Or summarize an exported JSON list of closed-position rows
python3 directional_analytics_cli.py --input rows.json
```

Output is strict JSON. A non-finite profit factor (for example, no losing
verified trades yet) is emitted as `null` via `json_safe_summary()`.

## Entry feature snapshots

`executor-py/directional_feature_snapshot.py` builds a deterministic,
JSON-serializable snapshot at entry time. `DirectionalOrderExecutor` calls it
after risk budget reservation and any spot-balance precheck, immediately before
submitting the entry order. Snapshot capture is wrapped in a broad exception
handler: persistence or serialization failures log a warning and never block,
delay, or abort a live entry.

Captured fields include:

- `schema_version`, `captured_at_ms`, venue/symbol/market/side/strategy;
- signal state: action, regime, entry, initial stop, TP1/TP2, ATR, swing levels,
  signal timestamp;
- sizing: quantity, risk budget, reserved risk amount, notional;
- execution intent: order type, side, acceptance/reason, and optional execution
  detail fields (`spread_pct`, `estimated_slippage_pct`,
  `available_depth_quote_usdt`, `estimated_execution_price`);
- optional caller-supplied `extra` metadata.

Snapshots are stored in the `directional_feature_snapshots` table (idempotently
created in `configs/init.sql`), keyed by `position_id` with a JSONB `snapshot`
column. Persistence methods on `PostgresStore`:

```python
store.record_directional_feature_snapshot(position_id, snapshot_dict)
rows = store.list_directional_feature_snapshots(limit=1000)
```

Snapshots are descriptive research data for later cohort analysis and model
experiments. They are not read by live risk or execution decisions.

## Safe rollout notes

- Schema creation is additive and idempotent (`CREATE TABLE/INDEX IF NOT
  EXISTS`), so existing databases keep their data and startup migrations remain
  safe.
- The snapshot hook is best-effort; a missing or failing research table cannot
  cause an entry to fail closed.
- Production analytics should be interpreted on verified rows only. Track the
  estimated/incomplete counts alongside headline numbers because they indicate
  unresolved venue reconciliation gaps.
