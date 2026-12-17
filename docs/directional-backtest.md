# Directional Trading v1 — Offline Backtest

The offline backtester replays **already-validated signals** from the deterministic
4H/1H/15M strategy pipeline. It does not generate signals from raw candles. The
signal CSV must therefore be produced by a separate historical replay of the
same strategy rules; do not manually cherry-pick profitable signals.

## Input CSV

`signals.csv` columns:

- `timestamp_ms,symbol,side,market_type,entry_reference,initial_stop,tp1_price,tp2_price,contract_multiplier`
- `side` is `LONG` or `SHORT`; market type is `spot` for LONG or
  `linear_perpetual` for SHORT.
- `timestamp_ms` is the open timestamp of the already-closed 15-minute signal candle; it identifies the signal candle. The first forward bar must have a later timestamp.

`bars.csv` columns:

- `timestamp_ms,symbol,open,high,low,close,atr_1h,swing_low_1h,swing_high_1h,regime,funding_rate_pct`
- `regime` must match a `MarketRegime` value (for example `BULLISH_STRONG`).
- Funding is expressed as a percentage per bar; it is applied only to perpetual trades.

## Run

From `executor-py`:

```bash
python directional_backtest_cli.py \
  --signals signals.csv --bars bars.csv \
  --initial-equity-usdt 1000 --risk-pct 0.01 \
  --max-trade-risk-usdt 1 --max-daily-loss-usdt 3 \
  --fee-pct-per-side ACTUAL_FEE_PERCENT \
  --slippage-pct-per-side CONSERVATIVE_SLIPPAGE_PERCENT \
  --quantity-step EXCHANGE_QUANTITY_STEP \
  --minimum-quantity EXCHANGE_MINIMUM_QUANTITY \
  --minimum-notional-usdt EXCHANGE_MINIMUM_NOTIONAL \
  --trailing-buffer-atr CALIBRATED_ATR_BUFFER \
  --funding-buffer-pct CONSERVATIVE_FUNDING_BUFFER_PERCENT \
  --allocation-cap-usdt 50 --output backtest-report.json
```

## Live-parity portfolio backtest

`DirectionalBacktester` remains the conservative sequential reference. For
multi-symbol campaigns that need to mirror the live portfolio constraints, use
`directional_portfolio_backtest.DirectionalPortfolioBacktester` with
`PortfolioBacktestConfig` (imported from `directional_portfolio_types`).

Additional live-parity behavior:

- concurrent positions up to `max_open_positions` (one per symbol);
- `max_entries_per_day`, `min_seconds_between_entries`;
- per-symbol normal and emergency cooldown windows after a close;
- TP1 profit-lock stop (`profit_lock_ratio`) and monotonic ATR-buffered trailing;
- optional adverse spread cost per side (`spread_pct_per_side`) in addition to
  fees and slippage;
- side-specific thesis invalidation: LONG exits only on bearish/extreme regimes,
  SHORT exits only on bullish/extreme regimes (sideways does not close).

Same-bar exit ambiguity still assumes the stop is hit before targets, and
funding is still charged/credited conservatively per perpetual bar. This is a
research simulator, not proof of live execution quality.

## Conservative assumptions and limitations

- Entry is at the first forward bar's open with adverse slippage.
- If stop and target are both touched within one OHLC bar, the stop is assumed first.
- Fees are charged on entry and every exit fill; slippage is adverse on both sides.
- Positive funding is credited to perpetual SHORT positions; negative funding is debited.
- TP1 partial close, TP2, thesis invalidation and ATR-buffered trailing stops are replayed.
- One trade is simulated at a time across the portfolio, so this is a conservative
  sequential allocation model, not a full multi-position portfolio simulator.
- No arbitrary holding-period exit is imposed unless `--max-holding-bars` is supplied.
- Fee, slippage, funding buffer, lot-size, minimum-notional, and trailing-buffer values are
  required inputs; do not use placeholder values. Use the actual venue contract
  specifications and measured/conservative cost assumptions.
- The report is research evidence only. It does not prove live execution quality,
  exchange-side stop behavior, or out-of-sample profitability.
