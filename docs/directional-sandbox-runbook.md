# Directional Trading v1 — Exchange Sandbox Runbook

## Safety state

Directional Trading is intentionally **disabled by default** in
`configs/directional_v1.yaml`. The runtime refuses to start if
`DIRECTIONAL_TRADING_ENABLED=true` while `DRY_RUN=true`; the directional
executor is not a simulated paper broker. Do not use production API keys for
this runbook.

## Preconditions before sandbox activation

1. Create exchange **testnet/sandbox-only** API credentials with trading access
   limited to the required spot/perpetual markets. Do not enable withdrawals.
2. Confirm the selected exchange and product actually support sandbox order
   placement, position queries, and conditional stop-market orders through the
   installed CCXT version. Unsupported protection fails closed; do not bypass it.
3. Keep `universe_mode: hedge_shared`; it is mandatory for enabled
   Directional Trading. Static symbol lists and manual per-symbol routes are
   rejected so the Hedge route-matched asset pool remains the only asset source.
   Configure equity routes, per-venue balance parameters, risk percentage,
   per-trade risk cap, daily/portfolio risk caps, stop buffer, TP reward/risk,
   and execution
   limits. Keep total allocation at USD 50 combined across the configured venues.
4. Keep `enabled: false` until the values above are reviewed and sandbox
   credentials have been verified independently.

## v1 scope and Futures collateral model

The v1 acceptance path supports Spot LONG and standalone Futures SHORT only.
Although the position model can represent a Futures SHORT child, automatic child
hedge orchestration is deferred: trigger conditions, hedge ratio, and linked
parent/child exit semantics are not specified or enabled by the runner. Do not
count child-hedge behavior as a v1 acceptance item.

For standalone Futures SHORT sizing, the runner requires a valid free-USDT
balance for the selected Futures venue and caps notional at free collateral
divided by (1 + futures_margin_buffer_pct/100). This is a conservative 1x margin
floor plus configured headroom, not a query or guarantee of the exchange's
actual initial-margin tier or leverage setting. Keep entries disabled if venue
collateral semantics or actual margin requirements have not been independently
verified.

## Required environment

Use sandbox-only credentials and a sandbox-capable exchange configuration:

- `CEX_SANDBOX=true`
- `DRY_RUN=false` (required by the current CCXT order-adapter runtime)
- `DIRECTIONAL_TRADING_ENABLED=true` (only after config review)
- `DATABASE_URL` pointing to the isolated development/sandbox PostgreSQL database
- `REDIS_URL` pointing to the isolated development/sandbox Redis instance
- OKX and MEXC API credentials only if those venues are selected in the config

Never put credentials in YAML, Git, CI logs, or issue comments. Use the VPS
secret/environment mechanism. Verify `CEX_SANDBOX=true` is active before
starting the executor; a misconfigured exchange sandbox endpoint is a stop
condition.

## Sandbox acceptance checks

- Startup preflight and PostgreSQL schema migrations succeed.
- The runtime's recovery/reconciliation gate completes before new entries.
- A sandbox entry creates one position and one durable signal claim.
- The exchange confirms the protective stop and the adapter verifies its side,
  quantity, trigger price, and open state.
- Partial TP updates the protective-stop quantity before the position is marked
  protected again.
- Restart recovery finds every open sandbox position and its stop.
- A simulated or sandbox stop hit closes the position; no duplicate close order
  is sent after the exchange is already flat.
- Unknown entry submission remains in emergency state and blocks new entries
  until reconciled.
- Kill switch blocks new entries but monitor/reconcile/exit workers continue.
- The total allocation never exceeds USD 50 across the venues.

## Stop conditions

Stop the sandbox run and keep Directional Trading disabled if exchange-side stop
verification fails, balances cannot be reconciled, an entry submission remains
unknown, a database write fails after an exchange order, or any open position is
not protected. Do not change the code to ignore these conditions.

## Production boundary

This runbook does not authorize production orders or VPS deployment. Production
activation requires a separate release decision after out-of-sample backtest,
sandbox acceptance, fault testing, and an owner-reviewed rollback plan.

## Shared scanner and Directional data flow

The Hedge Go scanner is the single shared market-data producer and
Directional asset-universe authority. Directional consumes OHLCV snapshots only
for base assets in Hedge's route-matcher `MatchedBaseAssets` set. This is
structural route selection, not profitability selection: a selected asset
remains available even when Hedge emits no profitable arbitrage signal.
Directional does not consume Hedge arbitrage signals or funding/basis
profitability rejection outcomes.

The default Compose stack starts both Go processes:

- \`scanner\`: Hedge scanner and shared market-data producer.
- \`directional-scanner\`: analysis-only Go Directional candidate scanner.
- \`executor\`: Python runtime, which remains disabled for Directional entries
  unless the separately reviewed Directional configuration and sandbox gates
  are explicitly enabled.
- \`redis\` and \`postgres\`: shared infrastructure.

Start the stack with:

- \`podman compose up -d --build\`

### Shared market-data cadence

| Data | Cadence / freshness |
|---|---|
| Market discovery and registry | 15 minutes |
| Closed OHLCV snapshots (4H/1H/15M/5M) | 60 seconds |
| Hedge route orderbooks | Existing Hedge polling cadence; preserve its 2.5-second freshness requirement |
| Additional orderbooks for Hedge-selected Directional assets | Poll every 10 seconds |
| Redis shared orderbook publication | Every 5 seconds; 15-second TTL and timestamp freshness validation |
| Directional Python scan loop | 60 seconds configured; candidate polling can run sooner |

The shared universe is restricted to base assets in Hedge's current
`MatchResult.MatchedBaseAssets` route-matcher result. This selection depends on
active market availability, healthy configured CEXs, and enabled Hedge route
policies, not on funding/basis profitability. For each selected base, the
producer publishes active Spot and linear USDT Futures records for every
available venue, including a single-venue record for analysis. Directional must
not add an independent top-volume asset universe or repeat Hedge's venue-count
eligibility check. The current entry strategy separately requires at least two
independently configured venue candidates of the same market type to produce
the same directional signal on the same candle before selecting one route for
execution. Each candidate must also have explicit per-venue
`risk.balance_params`, a fresh shared orderbook, and valid market constraints.
This synchronized-signal requirement is a strategy-correctness and execution
safety check, not a second Hedge eligibility decision. A single-venue market
can be analyzed but cannot independently satisfy the current multi-venue
entry confirmation. It can be relaxed only through the explicit
`min_venues: 1` single-venue opt-out in `configs/directional_v1.yaml`; that
disables cross-venue confirmation and is never an implicit fallback. The
template uses `spot_long: auto` and `futures_short: auto`.

With `universe_mode: hedge_shared`, Python derives base assets and canonical
Spot/Futures symbols only from the current active pool published for Hedge
route-matched base assets. This is Hedge's structural route selection, not its
profitable-arbitrage output: a selected asset remains in the pool even when no
profitable Hedge signal is emitted. Symbols do not need to be copied into the
Directional configuration. Venue eligibility and execution checks still apply
independently for each candidate.

The Hedge scanner's existing fast orderbook polling is not slowed down. For
additional Directional-eligible markets outside the Hedge route matrix, the
same scanner process uses its existing exchange adapters and StateStore to
refresh orderbooks at a bounded 10-second cadence. It publishes the shared
orderbook, best bid/ask, and mid-price snapshots to Redis; no separate
Directional market-data collector process is introduced.

### Directional consumption and execution

- The Go Directional scanner reads the shared OHLCV opportunity pool and
  produces analysis-only candidates.
- Python reads the exact Redis OHLCV snapshot and verifies the candidate,
  schema, timestamps, and minimum two-CEX eligibility.
- Venue comparison uses the Hedge scanner's Redis orderbook and 5M candle
  snapshots. It compares spread, estimated slippage, depth, and exchange fee
  inputs from the configured market constraints.
- After one venue is selected, a live CCXT preflight refreshes that selected
  venue's 5M candles and orderbook immediately before order submission. If the
  live check fails, the entry is rejected; it does not fall back to another
  venue for that attempt.
- Open-position monitoring and account/order/protection operations continue
  to use the exchange clients directly where live account state is required.

Do not use an expired Redis snapshot as an execution price. A missing, stale,
ineligible, or inconsistent snapshot fails closed. This runbook does not
authorize production orders, production credentials, VPS deployment, or merge.
