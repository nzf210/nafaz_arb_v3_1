# Directional v1 — Signal Gate Diagnostics

`executor-py/directional_diagnose.py` is a **read-only** operator tool. It
reads the same Redis snapshots and candidates the live executor consumes and
explains every signal gate, so "no signal" becomes "blocked at gate X by Y".

It never writes to Redis, PostgreSQL, or an exchange. It only calls `GET`,
`SCAN`, and `HGETALL`.

## Run

Inside the executor container (after this revision is deployed):

```bash
# stack 1
podman exec nafaz_executor python /app/executor-py/directional_diagnose.py \
  --redis-url redis://127.0.0.1:6379/0

# stack 2 (hedge/second stack)
podman exec nafaz_executor_2 python /app/executor-py/directional_diagnose.py \
  --redis-url redis://127.0.0.1:6380/0
```

Pass `--config` if the runtime uses a non-default `DIRECTIONAL_CONFIG_PATH`.
Use `--symbol BTC/USDT` / `--exchange okx` to focus, `--json` for machine
output, and `--taker-fee 0.0005` to match a specific venue's taker fee.

## What it prints

1. **Pipeline health** — scanner health, `core:kill_switch`, universe
   presence/age/counts, and active candidate count.
2. **Scanner metrics** — `opportunities_seen`, `candidates_written`, and
   cumulative `rejected:*` reasons from the Go screen.
3. **Executor metrics** — `scans`, `spot_no_signal:<reason>`,
   `spot_insufficient_venues`, and sizing/execution rejections.
4. **Per-candidate gates** — 4H regime (`adx`, `atr%`, `slope%`), 15M breakout
   (`close` vs `trig`, `brk%`, `vol`), stop/risk (`stop%`), target reward/risk
   (`rr`), estimated cost, and the authoritative verdict.

## Reading the verdicts

| Signal | Meaning | Next action |
|---|---|---|
| `opportunities_seen` 0 | Hedge universe empty | Inspect the Hedge scanner, not Directional |
| `candidates_written` 0 with `rejected:*` | Go screen blocks all markets | Check staleness/gap/history reasons |
| `regime_blocks_entry:SIDEWAYS/UNCERTAIN` | 4H alignment/ADX too strict | Tune `regime.adx_weak_min`; alignment is hard-coded |
| `entry_not_confirmed:volume_confirmation_missing` | 15M volume below threshold | Tune `entry.minimum_volume_ratio_15m` |
| `entry_not_confirmed:upside_structure_break_not_confirmed` | No 15M breakout | Expected; do not force |
| `no_structure_target_meets_net_reward_risk` | No overhead 1H target or RR too low | Fix target model (ATR fallback), not RR alone |
| `spot_insufficient_venues` | Venues disagree or one lags a candle | Inspect snapshot freshness/sync |
| `spot_rejected_budget/sizing` | Risk/venue minimums block execution | Inspect equity/allocation and minimum notional |
| `entry_gate_blocked:<reason>` | Durable entry throttle blocked a confirmed signal | Expected after closes; investigate only if `consecutive_emergency_exit_halt` persists |
| `halted` in executor metrics | Kill switch is active | Clear `core:kill_switch` deliberately |

## Cost model

The report approximates the live cost as `2 * taker_fee + 2 * max_slippage_pct
/ 100 + funding_buffer_pct / 100` of notional. The live executor instead reads
the venue's actual taker fee from CCXT, so a borderline `rr` here may still be
rejected live. This is a diagnostic approximation, not an execution simulator.
