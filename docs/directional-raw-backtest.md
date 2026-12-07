# Directional v1 — Raw OHLCV Backtest CLI

The raw replay CLI builds historical signals from 4H, 1H, and 15M OHLCV
candles by calling the production `evaluate_directional_signal()` evaluator,
then passes the resulting signals and chronological 15M bars to the existing
`DirectionalBacktester`.

It is an offline research tool. It does not connect to an exchange, submit
orders, or start the live executor.

## Input CSV formats

All timestamps are **candle-open UTC milliseconds**. Files must be chronological
with no duplicate timestamps.

Each OHLCV CSV (`--ohlcv-4h`, `--ohlcv-1h`, `--ohlcv-15m`) requires:

```csv
timestamp_ms,open,high,low,close,volume
1728000000000,100.0,101.0,99.0,100.5,1200.0
```

For `linear_perpetual`, `--funding-csv` is mandatory and must contain:

```csv
timestamp_ms,funding_rate_pct
1728000000000,0.01
```

Funding timestamps are matched to 15M candle-open timestamps. A missing key is
treated as no funding event for that 15M bar; provide a complete historical
funding series from a trusted source if the instrument's funding schedule
requires it. The CLI does not fetch or infer funding history.

## Run

From `executor-py/`, inspect the exact supported options first:

```bash
python directional_raw_backtest_cli.py --help
```

A Spot replay command has this shape (replace every angle-bracket value with
the strategy, exchange-cost, and risk settings selected for the experiment):

```bash
python directional_raw_backtest_cli.py \
  --symbol BTC/USDT --market-type spot \
  --ohlcv-4h data/BTCUSDT-4h.csv \
  --ohlcv-1h data/BTCUSDT-1h.csv \
  --ohlcv-15m data/BTCUSDT-15m.csv \
  --ema-fast-period <fast> --ema-slow-period <slow> \
  --adx-period <adx-period> --atr-period <atr-period> \
  --slope-lookback <slope-lookback> --volume-lookback <volume-lookback> \
  --minimum-volume-ratio-15m <minimum-volume-ratio> \
  --stop-buffer-atr <stop-buffer-atr> \
  --cost-per-unit-usdt <cost-per-unit-usdt> \
  --minimum-net-reward-risk <minimum-net-reward-risk> \
  --adx-sideways-max <adx-sideways-max> \
  --adx-weak-min <adx-weak-min> --adx-strong-min <adx-strong-min> \
  --atr-pct-extreme-min <atr-pct-extreme-min> \
  --initial-equity-usdt <initial-equity> --risk-pct <risk-fraction> \
  --max-trade-risk-usdt <max-trade-risk> \
  --max-daily-loss-usdt <max-daily-loss> \
  --fee-pct-per-side <fee-percent> \
  --slippage-pct-per-side <slippage-percent> \
  --funding-buffer-pct <funding-buffer-percent> \
  --quantity-step <quantity-step> --minimum-quantity <minimum-quantity> \
  --minimum-notional-usdt <minimum-notional> \
  --trailing-buffer-atr <trailing-buffer-atr> \
  --output results/BTCUSDT-spot-backtest.json
```

For `linear_perpetual`, use `--market-type linear_perpetual`, provide
`--funding-csv data/BTCUSDT-funding.csv`, and set the correct
`--contract-multiplier` for the contract. Do not reuse Spot fee, slippage,
funding, or quantity precision assumptions for a Futures venue without
verifying them.

The output JSON records the replay mode, input candle counts, generated signal
count, replay bar count, trades, skipped signals, and performance summary.
Preserve the input files, configuration values, and output together so each
experiment is reproducible.

## Interpretation limits

- The replay excludes forming candles and filters each timeframe by its close
  time at every 15M decision point.
- Signals are generated from the same production signal evaluator; this does
  not by itself prove parity of every live execution, exchange-fill, or
  protection behavior.
- Use distinct in-sample, validation, and out-of-sample date ranges. Do not
  tune parameters on the final holdout.
- Historical fee, slippage, funding, precision, and contract metadata must be
  sourced for the relevant venue and date range. Results are not meaningful if
  these inputs are guessed.
- The current backtester models a conservative stop-first outcome when stop
  and target are both touched in one OHLCV bar. It remains a bar-level
  approximation, not tick-level execution simulation.


## Research diagnostics added to JSON output

The raw replay report includes a `side_metrics` object for LONG and SHORT
separately. Each side reports trade count, win rate, profit factor, net
expectancy per trade, net PnL, and the share/count of pre-TP1 stop-outs.

`pre_tp1_stop_out_rate_pct` is a conservative **failed-breakout proxy**:
a trade exited at its stop before TP1 was reached. It is not a pure structural
false-breakout label; a trailing stop after TP1 is deliberately excluded.
The report embeds this definition so downstream analysis does not silently
reinterpret the metric.

The walk-forward API returns independent test-fold reports. Use
`walk_forward_results_to_dict(results)` from
`directional_walk_forward.py` to serialize per-fold and pooled test-only
LONG/SHORT metrics. Pool only the trades from test windows; do not combine
training or validation trades into out-of-sample performance.

Before a market-performance run, retain the original venue, symbol, market
type, UTC candle-open timestamps, download time, missing-candle policy, fee
schedule, quantity/contract metadata, and (for perpetuals) the full historical
funding series. Never replace missing funding history with an assumed zero
series and describe it as measured funding.
