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

## Nested walk-forward optimization

`directional_optimizer.run_nested_walk_forward()` adds leakage-safe parameter
selection on top of the fold harness. For each fold it:

1. evaluates every caller-supplied variant on the fold's train and validation
   windows;
2. scores validation reports with `OptimizationCriteria` (`min_trades`,
   `min_expectancy_usdt`, `min_profit_factor`, `max_drawdown_pct`);
3. rejects variants that fail validation criteria and picks the highest
   validation score with deterministic ID tie-breaking;
4. evaluates the selected frozen configuration **once** on the test window;
5. records the selected market/regime/backtest configs and all candidate
   train/validation reports for audit.

If no variant passes validation criteria, the fold is left untested
(`test_report=None`, `selection_reason="no_variant_passed_validation_criteria"`).
Test-window data is never inspected during selection. Use
`cartesian_variants()` to build a named grid from `market.*`, `regime.*`, and
`backtest.*` override axes, keeping grids intentionally small to limit multiple
testing bias.

## Important limitation

The module also exposes `run_parameter_sensitivity()`, which evaluates
caller-supplied frozen configuration variants over the same folds. It reports
each variant independently and never chooses a winner. Use variants that
change one parameter family at a time where possible, and compare fold-level
trade count, net PnL, expectancy, profit factor, drawdown, and regime behavior.

The original `run_walk_forward()` runner still does not optimize parameters; it
assumes each fold's parameters were frozen before the test window. The nested
optimizer is the supported way to select parameters without looking at test
results. Both remain evaluation harnesses, not evidence of strategy
profitability. A valid campaign still requires a curated historical dataset,
venue/date-specific fees and funding, missing-data and delisting treatment,
parameter sensitivity, regime segmentation, and a final untouched out-of-sample
holdout.

For Futures, provide an explicit historical funding map to the runner. Do not
substitute zero or guessed funding rates for missing historical records.
