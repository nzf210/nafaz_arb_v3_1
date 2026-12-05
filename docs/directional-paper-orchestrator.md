# Directional paper orchestrator

`PaperDirectionalOrchestrator` connects an already evaluated and sized Directional signal to the production position and exit lifecycle managers while using only `PaperDirectionalRuntime` adapters. It does not instantiate a CCXT client, query an exchange, or import the live order adapter.

## Scope

- The caller supplies a validated position payload, quantity, accepted execution plan, risk budget, and deterministic position/client-order identifiers. Signal evaluation, venue selection, market constraints, and sizing remain upstream responsibilities.
- The orchestrator persists the position, reserves risk, submits the simulated entry, records the order, and requires verified protective-stop placement before returning a protected position.
- `process_exit_update` delegates TP1, TP2, stop, and trailing decisions to the existing `DirectionalExitManager`, injected with adapters owned by the paper runtime.
- The constructor validates adapter ownership against the supplied paper broker and refuses non-paper exchange identities or mismatched market types.

## Usage contract

Construct one orchestrator per paper market type and inject a durable `db_store`, risk manager, Redis-compatible kill-switch client, and `PaperDirectionalRuntime`. The `position` dictionary must contain the normal Directional position identity and strategy fields, including `position_id`, `risk_group_id`, `strategy_type`, `market_type`, `symbol`, `side`, `risk_budget_usdt`, `current_sl`, `tp1_price`, and `tp2_price`.

Derive `position_id` and `client_order_id` deterministically from the upstream signal identity. A retry against a store that already contains the position is rejected by the position manager/store; callers must load and reconcile that existing position rather than create a second one.

## Safety and limitations

This is a paper-only lifecycle adapter, not a complete autonomous strategy runner. It does not evaluate candles, choose venues, calculate size, or construct the production DB store. The paper SQLite broker ledger and the injected position store are separate persistence domains; a process crash between broker persistence and position-store persistence can require manual reconciliation. SQLite paper ledger remains single-process/single-writer.

Fees and funding are not fully settled by the paper broker; exit PnL remains marked `INCOMPLETE` where the existing exit manager requires fee/funding reconciliation. This implementation does not satisfy the 30-day / 100-closed-position paper campaign gate and must not be used as evidence of profitability or as authorization for live trading.
