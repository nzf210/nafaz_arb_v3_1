# Directional v1 — Isolated paper broker component

`directional_paper_broker.py` provides in-memory order and protective-stop
adapters. `directional_paper_runtime.py` wraps them in an isolated SQLite-backed
runtime with snapshot persistence, append-only paper events, restart recovery,
and aggregate protective-stop reconciliation. Neither module has a CCXT
dependency, exchange client, HTTP client, or network call path.

The component supports:

- cash Spot LONG entry and reduction against bot-owned inventory above a
  pre-entry balance baseline;
- standalone linear-perpetual SHORT entry and reduce-only close simulation;
- deterministic market fills, optional fill-fraction injection, and limit
  orders that remain open until canceled when they are not marketable;
- protective stop placement, verification-compatible normalized orders,
  cancellation, and OHLC-bar stop triggering with a durable simulated fill order;
- partial position reduction, full/partial close, open-entry cancellation, and
  mark-price updates through persisted runtime operations;
- client-order-ID idempotency for entry submission.

## Current boundary

This is **not yet a complete paper runtime** and does not satisfy the 30-day /
100-position paper-campaign gate.

It is deliberately not wired into `build_directional_runtime()` and cannot
receive production exchange clients. Its own SQLite ledger persists broker
snapshots and runtime events and can recover state after process restart.
`reconcile()` checks persisted orders and aggregate open-stop coverage against
simulated exposure. This is paper-state reconciliation only; it does not
validate real venue balances or exchange-side orders. The SQLite ledger is a
single-process/single-writer test ledger; it is not a multi-process coordination
or production persistence replacement. The runtime does not automatically construct or orchestrate the production
signal runner, position monitor, or exit manager, nor does it maintain the
production PostgreSQL position/risk records. An integration test exercises the
production Directional exit manager against the paper adapters for TP1 partial
reduction and stop cancel/re-protection, but that is not yet an end-to-end
strategy runtime or campaign. Its partial-exit and close methods remain
broker-level simulation primitives. It does not model
venue-specific fees, funding settlement schedules, queue priority, latency,
market impact, exchange precision, liquidation, or every partial-fill/cancel
race.

The existing directional exit manager deliberately marks PnL incomplete when
fee/funding provenance is missing. Do not interpret in-memory broker fills as
verified net PnL or as a completed paper campaign.

## Safety property

The broker exposes only simulation methods and does not accept an exchange
client. The order adapter has no `exchange` attribute and does not delegate to
CCXT. This makes it suitable as a building block for a separately assembled
paper-only runtime, but runtime wiring and a test proving that no live order
adapter can be instantiated remain required before PT-001 can be marked PASS.
