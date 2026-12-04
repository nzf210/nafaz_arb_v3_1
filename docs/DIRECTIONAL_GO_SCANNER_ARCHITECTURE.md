# Directional Go Scanner — Layered Architecture (v1)

## Decision

Directional has its own Go scanner process on `feat/directional-trading-v1`. It reuses the Go toolchain and shared adapter/domain foundations from the Hedge scanner, but it does not consume Hedge arbitrage signals and does not depend on the Hedge process being alive.

The intended data flow is:

1. **Go Market Scanner (shared market ingestion):** discovers instruments and collects normalized market data.
2. **Redis Opportunity Pool:** stores a bounded snapshot of eligible market candidates and their source metadata. Hedge rejection is metadata, not an exclusion rule.
3. **Go Directional Scanner:** consumes the Opportunity Pool, validates data quality/freshness, evaluates 4H regime, 1H structure, 15M confirmation, and records 5M execution reference context.
4. **Python Directional Engine:** performs portfolio/risk sizing and coordinates the existing execution lifecycle.
5. **Directional Executor:** remains downstream of all validation and risk controls.

## Redis contract

- Input snapshot key: `directional:opportunities:active`
- Output Pub/Sub channel: `directional:candidates`
- Durable candidate key prefix: `directional:candidate:`
- Candidate schema: `directional.v1`

The input key contains a JSON array of Opportunity records. Each record includes an immutable `opportunity_id`, exchange, canonical symbol, market type, Hedge disposition metadata, a market snapshot timestamp, and closed OHLCV candles for 4h/1h/15m/5m.

A Hedge-rejected opportunity remains eligible for Directional evaluation unless it fails a shared data-quality, venue, market-status, or safety gate. A strategy-specific Hedge rejection such as insufficient arbitrage spread must never be interpreted as a Directional rejection.

## Go Directional scanner v1 implementation boundary

The standalone process is analysis-only. It reads the Opportunity Pool, rejects stale/invalid/incomplete data, evaluates:
- 4H EMA regime (bullish => Spot LONG; bearish => Futures SHORT candidate).
- 1H structural breakout/breakdown.
- 15M breakout/breakdown plus relative-volume confirmation.
- 5M closed-candle reference price and freshness for downstream execution optimization.

It publishes candidate events and stores expiring candidate records. It cannot submit exchange orders, size positions, or bypass Python risk/execution controls.

## Important integration work still required

The current Hedge Go scanner publishes Arbitrage signals and its existing state currently contains orderbook/funding data; it does not yet populate this Directional OHLCV Opportunity Pool contract. A subsequent integration step must:
1. Extend the Go market-data adapter contract with bounded OHLCV retrieval for 4h/1h/15m/5m.
2. Publish complete Opportunity snapshots into `directional:opportunities:active`, including both Hedge-passed and Hedge-rejected candidates.
3. Add contract tests for snapshot freshness, symbol/market mapping, duplicate IDs, TTL/expiry, and Redis outage.
4. Add a Redis-backed Python candidate consumer and change the Directional runtime so it no longer independently polls OHLCV for entry scanning. Existing CCXT orderbook/execution and position-monitoring paths must be migrated deliberately, not silently removed.

No live orders, production credentials, deployment, or merge are authorized by this change. The Go scanner defaults to dry-run and refuses non-dry-run operation.
