# Directional Go Scanner — Layered Architecture (v1)

## Decision

Directional has its own Go scanner process on `feat/directional-trading-v1`. It reuses the Go toolchain and shared adapter/domain foundations from the Hedge scanner, but it does not consume Hedge arbitrage signals and does not depend on the Hedge process being alive.

The intended data flow is:

1. **Go Market Scanner (shared market ingestion):** discovers instruments and collects normalized market data.
2. **Redis Opportunity Pool:** stores a bounded snapshot of eligible market candidates and their source metadata. Hedge rejection is metadata, not an exclusion rule.
3. **Go Directional Scanner:** consumes the Opportunity Pool, validates data quality/freshness, evaluates 4H regime, 1H structure, 15M confirmation, and records 5M execution reference context. It writes a durable expiring candidate and a latest-candidate key.
4. **Python Directional Engine:** requires the latest Go candidate, reads the exact same per-market OHLCV snapshot from Redis, revalidates the full Python signal/stop/target logic, then performs portfolio/risk sizing and coordinates the existing execution lifecycle.
5. **Directional Executor:** remains downstream of all validation and risk controls.

## Redis contract

- Input snapshot key: `directional:opportunities:active`
- Output Pub/Sub channel: `directional:candidates`
- Durable candidate key prefix: `directional:candidate:`
- Candidate schema: `directional.v1`

The input key contains a JSON array of Opportunity records. Each record includes an immutable `opportunity_id`, exchange, canonical symbol, market type, Hedge route-selection metadata, a market snapshot timestamp, and closed OHLCV candles for 4h/1h/15m/5m. The publisher also writes each record to `directional:opportunity:{exchange}:{canonical_symbol}` with a 2-minute TTL. The initial producer refreshes every 60 seconds and caps the pool at 10 markets per exchange/market-type route (up to 60 for three venues), ranked by reported 24h volume within each route.

A Hedge-rejected opportunity remains eligible for Directional evaluation unless it fails a shared data-quality, venue, market-status, or safety gate. A strategy-specific Hedge rejection such as insufficient arbitrage spread must never be interpreted as a Directional rejection.

## Go Directional scanner v1 implementation boundary

The standalone process is analysis-only. It reads the Opportunity Pool, rejects stale/invalid/incomplete data, evaluates:
- 4H EMA regime (bullish => Spot LONG; bearish => Futures SHORT candidate).
- 1H structural breakout/breakdown.
- 15M breakout/breakdown plus relative-volume confirmation.
- 5M closed-candle reference price and freshness for downstream execution optimization.

It publishes candidate events and stores expiring candidate records. It cannot submit exchange orders, size positions, or bypass Python risk/execution controls.

## Important integration work still required

The Hedge Go scanner now has an initial OHLCV publisher path that reads all discovered markets (not only Hedge route-matrix matches), selects up to 30 by discovered 24h volume, fetches 4h/1h/15m/5m candles through the OKX, Bybit, and MEXC adapters, and writes both a pool snapshot and per-market Redis snapshots. The `hedge_status` field describes route-matrix selection only; it is not a final Hedge signal verdict. Remaining integration work includes:
1. Run and harden the exchange adapter OHLCV contract tests against actual exchange response fixtures, including pagination/limit behavior and timestamp units.
2. Add production-grade bounded queueing and incremental per-symbol refresh instead of rebuilding the entire pool on each 60-second refresh.
3. Add contract tests for snapshot freshness, symbol/market mapping, duplicate IDs, TTL/expiry, and Redis outage.
4. Validate the Redis-backed Python entry provider end-to-end; entry OHLCV now reads the same Go snapshot and requires a current Go candidate, while open-position monitoring deliberately retains its live CCXT ticker/candle path.

No live orders, production credentials, deployment, or merge are authorized by this change. The Go Directional scanner defaults to dry-run and refuses non-dry-run operation. Candidate records have a 20-minute TTL, while Python polls for candidates at up to 30-second intervals (or a shorter configured interval). Python entry OHLCV is Redis-backed; live CCXT market data remains in use for open-position monitoring and execution optimization. The shared market scanner's Hedge signal dry-run setting does not disable the Redis Opportunity Pool publisher when a Redis address is configured.
