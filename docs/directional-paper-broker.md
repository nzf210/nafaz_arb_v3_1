# Directional v1 — Isolated paper broker component

`directional_paper_broker.py` provides in-memory order and protective-stop
adapters for deterministic tests. It has no CCXT dependency, exchange client,
HTTP client, or network call path.

The component supports:

- cash Spot LONG entry and reduction against bot-owned inventory above a
  pre-entry balance baseline;
- standalone linear-perpetual SHORT entry and reduce-only close simulation;
- deterministic market fills, optional fill-fraction injection, and limit
  orders that remain open until canceled when they are not marketable;
- protective stop placement, verification-compatible normalized orders,
  cancellation, and OHLC-bar stop triggering;
- client-order-ID idempotency for entry submission.

## Current boundary

This is **not yet a complete paper runtime** and does not satisfy the 30-day /
100-position paper-campaign gate.

It is not wired into `build_directional_runtime()`, the position monitor,
recovery/reconciliation loop, or a persistent paper ledger. Stop triggers
currently update in-memory broker state; they do not independently persist
position/order/PnL events into PostgreSQL. The simulator does not yet model
venue-specific fees, funding settlement schedules, queue priority, latency,
market impact, exchange precision, liquidation, or all partial-fill/cancel
races.

The existing directional exit manager deliberately marks PnL incomplete when
fee/funding provenance is missing. Do not interpret in-memory broker fills as
verified net PnL or as a completed paper campaign.

## Safety property

The broker exposes only simulation methods and does not accept an exchange
client. The order adapter has no `exchange` attribute and does not delegate to
CCXT. This makes it suitable as a building block for a separately assembled
paper-only runtime, but runtime wiring and a test proving that no live order
adapter can be instantiated remain required before PT-001 can be marked PASS.
