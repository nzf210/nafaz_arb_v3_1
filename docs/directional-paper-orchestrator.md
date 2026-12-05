# Directional paper orchestrator

`PaperDirectionalOrchestrator` connects an already evaluated and sized Directional signal to the production position and exit lifecycle managers while using only `PaperDirectionalRuntime` adapters. It does not instantiate a CCXT client, query an exchange, or import the live order adapter.

## Scope

- The caller supplies a validated position payload, quantity, accepted execution plan, risk budget, and deterministic position/client-order identifiers. Signal evaluation, venue selection, market constraints, and sizing remain upstream responsibilities.
- The orchestrator persists the position, reserves risk, submits the simulated entry, records the order, and requires verified protective-stop placement before returning a protected position.
- `process_exit_update` delegates TP1, TP2, and trailing decisions to the existing `DirectionalExitManager`; `process_bar` simulates OHLC stop fills and reconciles their order, PnL status, position closure, and risk release.
- The constructor validates adapter ownership against the supplied paper broker and refuses non-paper exchange identities or mismatched market types.

## Usage contract

Construct one orchestrator per paper market type and inject a durable `db_store`, risk manager, Redis-compatible kill-switch client, and `PaperDirectionalRuntime`. The `position` dictionary must contain the normal Directional position identity and strategy fields, including `position_id`, `risk_group_id`, `strategy_type`, `market_type`, `symbol`, `side`, `risk_budget_usdt`, `current_sl`, `tp1_price`, and `tp2_price`.

Derive `position_id` and `client_order_id` deterministically from the upstream signal identity. A retry against a store that already contains the position is rejected by the position manager/store; callers must load and reconcile that existing position rather than create a second one.

## Safety and limitations

This is a paper-only lifecycle adapter, not a complete autonomous strategy runner. It does not evaluate candles, choose venues, calculate size, or construct the production DB store. The paper SQLite broker ledger and the injected position store are separate persistence domains; a process crash between broker persistence and position-store persistence can require manual reconciliation. Call `recover()` on a newly constructed orchestrator before resuming a campaign. It restores the broker snapshot, checks open DB positions against simulated exposure and verified protective stops, and sets the kill switch when any mismatch or unprotected lifecycle state is found. Recovery is deliberately fail-closed: it does not invent missing fills, recreate stops, or silently repair either store. SQLite paper ledger remains single-process/single-writer.

Fees and funding are not fully settled by the paper broker; exit PnL remains marked `INCOMPLETE` where the existing exit manager requires fee/funding reconciliation. This implementation does not satisfy the 30-day / 100-closed-position paper campaign gate and must not be used as evidence of profitability or as authorization for live trading.


## Production runner integration

`PaperDirectionalRunner` composes the existing dependency-injected `DirectionalRunner`. It therefore reuses the same:
- `evaluate(symbol)` market-data signal interface;
- multi-venue candidate comparison and venue selection;
- risk-budget calculation;
- `size_directional_position` sizing and venue minimum checks;
- execution-plan preflight interface.

It replaces each candidate's `order_executor` with `PaperDirectionalOrderExecutor`. The paper facade claims the deterministic signal identity, derives deterministic paper position/client-order IDs, and calls `PaperDirectionalOrchestrator`. A duplicate signal claim does not create a second paper entry.

The caller must inject paper-safe `market_data_provider`, `execution_optimizer`, `risk_snapshot_provider`, and `constraints_provider` implementations. This module does not construct a CCXT client or live order adapter, but it cannot prove that arbitrary caller-supplied providers are offline. Do not inject live network-backed providers into a paper campaign.

## Failure handling

A filled quantity is persisted before entry-order bookkeeping. If order persistence, fill-price persistence, or protective-stop setup fails, the orchestrator moves the position into emergency handling and attempts a paper close through the production exit manager. The paper runner sets the kill switch if an entry does not reach verified `PROTECTED` state. Emergency-close failure remains visible and blocks further entries; it is not treated as a successful close.

The signal claim, paper broker ledger, and directional position database are still separate persistence operations. A crash between these operations can leave a claimed signal or broker fill requiring reconciliation. The deterministic IDs prevent blind duplicate submission but do not provide a single atomic transaction across those stores. Restart recovery validates the durable broker/position relationship and halts on ambiguity; it is not an automatic repair protocol. Risk reservations remain durable through the injected production store and are not reconstructed from broker balances.
