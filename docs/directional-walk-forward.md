# Directional v1 — Walk-forward evaluation

`directional_walk_forward.run_walk_forward()` evaluates multiple chronological
test windows using the raw OHLCV replay and the existing event-driven
backtester.

## Fold contract

Each `WalkForwardFold` declares:

- a training interval;
- a validation interval;
- a later, non-overlapping test interval;
- the market-data configuration, regime thresholds, and backtest risk/cost
  configuration frozen before that test interval.

Fold boundaries are UTC milliseconds. All three windows must be strictly
chronological. Test windows must not overlap and folds must be supplied in
test chronological order.

The runner retains historical candles before the test start as indicator
warmup, but truncates all input candles and funding records at the test end.
It evaluates only signals whose 15M decision candle closes inside the test
window and passes only test-window bars to the backtester. Each fold runs with
a fresh backtester/equity state.

## Important limitation

The runner **does not optimize parameters**. It assumes each fold's parameters
were selected using only that fold's training and validation data, then frozen
before the test window. Record the selection method and exact config with the
experiment. Do not choose parameters by looking at test results.

The module also exposes `run_parameter_sensitivity()`, which evaluates
caller-supplied frozen configuration variants over the same folds. It reports
each variant independently and never chooses a winner. Use variants that
change one parameter family at a time where possible, and compare fold-level
trade count, net PnL, expectancy, profit factor, drawdown, and regime behavior.

This is an evaluation harness, not evidence of strategy profitability. A valid
campaign still requires a curated historical dataset, venue/date-specific
fees and funding, missing-data and delisting treatment, parameter sensitivity,
regime segmentation, and a final untouched out-of-sample holdout.

For Futures, provide an explicit historical funding map to the runner. Do not
substitute zero or guessed funding rates for missing historical records.
