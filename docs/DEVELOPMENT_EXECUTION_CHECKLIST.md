# NAFAZ V3.1 — Development Execution Checklist

**Working branch:** `feat/directional-trading-v1`  
**Rule:** all development commits stay on this branch; do not modify `master`.  
**Operational boundary:** automated development uses mocks and isolated GitHub Actions services only. No production API keys, live orders, SSH, or VPS deployment. VPS verification remains an owner-operated release gate.

## Phase 0 — Baseline and source audit

- [x] Confirm branch and baseline commit.
- [x] Inspect existing CI, test layout, runtime configuration, executor, reconciliation, and PostgreSQL schema.
- [ ] Complete source-level audit of PnL/funding, exchange adapters, watchdog, restart recovery, and all critical execution paths.
- [ ] Record every remaining P0/P1 issue with file, function, evidence, and regression test.

## Phase 1 — Development and CI foundation

- [x] Run Go and Python suites in GitHub Actions.
- [x] Publish Go coverage and Python line/branch coverage artifacts.
- [x] Run PostgreSQL 16 as an isolated CI service.
- [x] Execute the real PostgreSQL concurrency verification script in CI.
- [x] Add a concurrent PostgreSQL signal-claim integration test.
- [x] Verify CI for commit `92e597d` and archive its measured coverage baseline.
- [ ] Raise coverage incrementally toward the project targets: Python line >=95%, branch >=90%; critical safety branches fully tested. Go coverage target to be set after package-level audit; do not infer it from a single aggregate number.

## Phase 2 — Stabilize existing arbitrage before new strategy work

- [x] Empty Redis position cache falls back to durable database state.
- [x] Merge non-empty Redis position state with PostgreSQL state to avoid hiding durable open positions.
- [x] Claim signal IDs atomically in PostgreSQL before order submission; Redis SET NX is fallback when PostgreSQL is unavailable.
- [x] Handle Leg B overfill and attempt reduce-only unwind.
- [x] Do not report emergency unwind success on insufficient close fill.
- [x] Verify exchange position is flat after emergency unwind; otherwise report unverified.
- [x] Reject future-dated order-book, funding, and collateral snapshots.
- [x] Automatically halt new entries on position drift or unavailable reconciliation data; clear only after healthy reconciliation.
- [x] Complete symmetric partial-fill and retry-edge tests: Leg A/Leg B cancel-race fills, remaining-quantity hedge retry, fail-closed market fallback, and retry-order aggregate price/fee reconciliation.
- [x] Verify emergency closes by order fill plus exchange position/balance flatness; test perpetual closes always retain `reduceOnly`, reject unsafe fallback, and preserve `reduceOnly` with OKX `posSide`.
- [x] Complete PnL, fee-currency conversion, funding settlement, and estimated-vs-verified accounting audit.
  - [x] Require executed close fills for realized prices; paired realized total requires both legs priced.
  - [x] Keep unsupported or partial fee-currency histories unavailable rather than assuming USDT or summing partial fees.
  - [x] Reject fee amounts with missing currency metadata; do not silently interpret absent currency as USDT.
  - [x] Require funding provenance and use exchange-specific pagination: MEXC page number, OKX bill-ID cursor (`pagingType=2`), and Bybit CCXT cursor pagination split into API-safe 7-day windows.
  - [x] Preserve unknown emergency unwind cost as NULL when no measured cost evidence exists.
  - [x] Verify unknown fee-token PnL is incomplete without fee estimation and estimated (never verified) with fallback fee rates.
  - [x] Deduplicate exit trade-fee backfill by stable trade ID and require complete trade amount to match the closed order fill before persisting the fee.
  - [x] Verify exit-fee trade retrieval for enabled CEXs: MEXC uses order-ID-scoped fills; OKX uses order-ID-scoped dynamic pagination with a hard page cap; both require stable trade IDs and exact aggregate filled-quantity reconciliation.
  - [x] Validate ADL rank values as finite integer levels 1–5; fractional, malformed, and unavailable exchange values remain unknown and trigger risk review.
  - [x] Add timestamp-aligned 1-minute historical candle conversion for non-stablecoin fee tokens on the same exchange, including inverse USDT/token markets; missing, stale, or misaligned candles fail closed.
  - [x] Mark candle-derived fee conversion as estimated (never verified), while direct exchange-reported USDT/stablecoin and base-asset-at-fill-price fees retain actual provenance.
  - [x] Use order-scoped entry and exit trade history where supported; require stable trade IDs and exact aggregate filled-quantity reconciliation for both entry and exit backfills.
  - [x] Validate CCXT funding-history mappings against MEXC, OKX, and Bybit endpoint contracts; malformed funding rows are rejected, and incomplete windows remain unavailable.
  - [x] Require explicit positive `interval_hours` for perpetual legs at the Go signal boundary and Python consumer; spot legs are exempt.
  - [x] Reject missing or invalid persisted perpetual-leg intervals in funding PnL math instead of silently assuming an 8-hour cycle.
  - [x] Validate exchange-specific funding and fee-history payload contracts for enabled OKX/MEXC markets; Bybit remains disabled in `configs/exchanges.yaml` but its funding history uses bounded 7-day windows.
- [x] Confirm DB schema migration rollback, idempotent re-run, and retry after injected SQL failure in isolated PostgreSQL schema; concurrent PostgreSQL signal claims are covered in CI.
- [x] Confirm kill-switch blocks new entries but never blocks margin monitoring or watchdog exits.
- [x] ADL monitoring reports unavailable/invalid rank data as unknown instead of silently treating it as rank 0; unknown data does not trigger an automatic early-unwind decision.
- [x] Re-run full suite after current hardening batch; complete Phase 2 fault-injection matrix for Redis kill-switch/lock outages, PostgreSQL signal-claim and migration failures, exchange request timeout, partial fills/cancel races, restart recovery, and reconciliation mismatch. Full Phase 5 paper-trading fault campaign remains a later release gate.

## Phase 3 — Directional Trading v1

- [ ] Keep directional execution isolated from the two-leg arbitrage executor.
- [ ] Implement 4H regime classifier and 1H structure analyzer.
- [ ] Implement 15M entry confirmation; 5M only for execution optimization.
- [ ] Implement Spot LONG and standalone Futures SHORT position types.
- [ ] Implement optional Futures SHORT hedge as a child of a Spot LONG parent, with shared risk budget. **Deferred from v1 acceptance:** runner opens standalone Futures SHORT only; trigger, hedge ratio, and parent/child exit semantics need a separate design.
- [ ] Implement hybrid risk sizing: percentage of directional equity capped in USDT and constrained by daily/portfolio limits.
- [ ] Enforce combined directional allocation of USD 50 across OKX and MEXC (not USD 50 per exchange).
- [ ] Implement dynamic structure/ATR stop, exchange-side protective stop, stop verification, TP1/TP2/trailing, and no-widening rule.
- [ ] Implement partial-fill handling, durable position/event schema, reconciliation, restart recovery, and idempotent order lifecycle.
- [ ] Fail closed if minimum order size, net reward/risk, margin, or exchange protection is unsuitable. Futures notional is conservatively capped using free USDT at a 1x margin floor plus required Futures margin buffer; this is not proof of the venue's actual margin tier.

## Phase 4 — Backtest and deterministic simulation

- [ ] Build historical data validation and leakage-safe train/validation/OOS splits.
- [ ] Include maker/taker fees, slippage, spread, funding, latency, partial fills, and missed fills.
- [ ] Test bullish, bearish, sideways, uncertain, and extreme-volatility regimes.
- [ ] Run parameter sensitivity and walk-forward checks; reject overfit settings.
- [ ] Produce trade-level and portfolio-level metrics, drawdown, expectancy, and failure analysis.

## Phase 5 — Paper trading and fault testing

- [ ] Run a realistic paper engine with exchange-side protection simulation.
- [ ] Verify zero unprotected positions and no duplicate entry on retries.
- [ ] Test exchange timeout, API error, partial fill, cancel race, DB outage, Redis outage, process crash, restart, and reconciliation mismatch.
- [ ] Complete at least 100 closed paper trades as a screening minimum, not as proof of statistical edge.
- [ ] Require positive out-of-sample net expectancy after all costs and operational safety gates.

## Phase 6 — Release candidate

- [ ] Freeze configuration and record exact commit SHA.
- [ ] Produce coverage, test, backtest, paper-trading, security, migration, rollback, and runbook evidence.
- [ ] Confirm no production credentials in CI artifacts/logs and no live order path enabled by automated tests.
- [ ] Obtain explicit approval before any production deployment.

## Phase 7 — Owner-operated VPS verification

- [ ] Owner verifies deployment, environment variables/secrets, services, migrations, logs, exchange connectivity, balances, and protective orders on VPS.
- [ ] Start in dry-run/shadow mode; confirm reconciliation and restart recovery.
- [ ] Enable live trading only after explicit owner approval and all release gates pass.

## Current measured baseline

Coverage values below are from the GitHub Actions coverage artifacts generated for CI run [#46709505054](https://github.com/nzf210/nafaz_arb_v3_1/actions/runs/46709505054) on commit `92e597d`; they are measured baselines, not claims of target attainment.

| Component | Metric | Baseline |
|---|---|---:|
| Go scanner | Statement coverage | 59.94% |
| Python executor | Source line coverage | 72.79% |
| Python executor | Source branch coverage | 61.79% |

**Status rule:** a checkbox is marked complete only after code/test evidence exists. A green CI run does not establish live-exchange, production PostgreSQL, or VPS correctness.


## Directional shared market-data integration

Implementation is confined to \`feat/directional-trading-v1\`. The Hedge Go
scanner is reused only as the shared market-data producer; Directional does
not consume Hedge arbitrage signals or strategy decisions.

- [x] Publish a cross-CEX market registry with independent Spot and linear
  Futures eligibility metadata.
- [x] Publish normalized shared orderbooks and best-bid/ask-derived price
  references from the Hedge scanner's StateStore.
- [x] Preserve Hedge's existing fast orderbook polling and add a bounded
  10-second refresh for additional Directional common markets.
- [x] Refresh the market registry every 15 minutes and OHLCV opportunity
  snapshots every 60 seconds.
- [x] Publish shared orderbooks every 5 seconds with a 15-second TTL.
- [x] Derive Directional's base-asset universe only from Hedge
  `MatchedBaseAssets`; include every Directional-eligible venue/market type
  for each selected asset, regardless of Hedge profitability outcome.
- [x] Make Directional compare Spot and Futures venues independently and
  require at least two execution-ready venues with matching signal-candle
  timestamps.
- [x] Use shared scanner orderbooks/5M candles for venue ranking and refresh
  the selected venue live before order submission.
- [x] Reject the selected venue on failed live preflight without trying a
  second venue for the same signal attempt.
- [x] Add automatic multi-venue Futures contract and per-venue balance-route
  validation.
- [x] Start the shared scanner and analysis-only Directional scanner in the
  default Compose stack; keep Directional order entry disabled by default.
- [ ] Obtain a green full Go/Python CI run for the final branch head.
- [ ] Complete Redis failure, rate-limit, exchange-contract, and sandbox soak
  tests before any production release decision.
