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
3. Populate `configs/directional_v1.yaml` with explicitly approved symbols,
   symbol routes, equity routes, balance parameters, risk percentage, per-trade
   risk cap, daily/portfolio risk caps, stop buffer, TP reward/risk, and execution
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

## Container composition

The default `compose.yaml` is the Directional stack: `executor`, `redis`,
and `postgres`. The Go `scanner` service is assigned to the opt-in Compose
profile `hedge` and is not started by the default `podman compose up`.

- Directional: `podman compose up -d --build`
- Hedge/arbitrage: `podman compose --profile hedge up -d --build`

The Directional executor obtains candles, tickers, and order books directly
through its CCXT clients. It does not read `core:signals` from the scanner.
