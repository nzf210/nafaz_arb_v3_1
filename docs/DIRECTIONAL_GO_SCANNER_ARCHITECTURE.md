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

The input key contains a JSON array of Opportunity records. Each record includes `schema_version=directional.v1`, an immutable `opportunity_id`, exchange, canonical symbol, market type, Hedge route-selection metadata, a market snapshot timestamp, and closed OHLCV candles for 4h/1h/15m/5m. The consumer rejects unsupported input schema versions. Candidate records carry the screening EMA periods; Python rejects any Go/Python EMA configuration mismatch. The Go producer keeps both Hedge route-selected and not-selected markets in the pool; only markets that pass shared venue/market activity and OHLCV availability checks are published. The publisher also writes each record to `directional:opportunity:{exchange}:{canonical_symbol}` with a 2-minute TTL. The initial producer refreshes every 60 seconds and caps the pool at 10 markets per exchange/market-type route (up to 60 for three venues), ranked by reported 24h volume within each route.

A Hedge-rejected opportunity remains eligible for Directional evaluation unless it fails a shared data-quality, venue, market-status, or safety gate. A strategy-specific Hedge rejection such as insufficient arbitrage spread must never be interpreted as a Directional rejection.

## Go Directional scanner v1 implementation boundary

The standalone process is analysis-only. It reads the Opportunity Pool, rejects stale/invalid/incomplete data, evaluates:
- 4H EMA regime (bullish => Spot LONG; bearish => Futures SHORT candidate).
- 1H structural breakout/breakdown.
- 15M breakout/breakdown plus relative-volume confirmation.
- 5M closed-candle reference price and freshness for downstream execution optimization.

It publishes candidate events and stores expiring candidate records. It cannot submit exchange orders, size positions, or bypass Python risk/execution controls.

## Important integration work still required

The Hedge Go scanner now has an initial OHLCV publisher path that reads all discovered markets (not only Hedge route-matrix matches), selects up to 30 by discovered 24h volume, fetches 4h/1h/15m/5m candles through the OKX, Bybit, and MEXC adapters, and writes both a pool snapshot and per-market Redis snapshots. The `hedge_status` field describes route-matrix selection only; it is not a final Hedge signal verdict. Remaining enterprise acceptance work includes:
1. Run exchange adapter OHLCV contract tests against recorded and live sandbox response fixtures, including pagination/limit behavior, timestamp units, zero-volume bars, and symbol mapping.
2. Add a bounded incremental per-symbol refresh scheduler with fair venue quotas and backpressure; the current pool refresh is bounded to six concurrent fetch workers and up to ten markets per venue/market-type route, but still rebuilds a full selected pool on a 60-second cadence.
3. Add Redis integration tests for failover, connection saturation, atomic candidate claims, stale pool expiry, and restart recovery.
4. Add golden parity fixtures that compare Go screening bias with Python EMA output across the same candle windows, and Python final signal output against the exact same Redis snapshot.
5. Complete load, soak, chaos, and sandbox campaigns. CI unit tests alone do not constitute enterprise production approval.

No live orders, production credentials, deployment, or merge are authorized by this change. The Go Directional scanner defaults to dry-run and refuses non-dry-run operation. Candidate records have a 20-minute TTL, while Python polls for candidates at up to 30-second intervals (or a shorter configured interval). Python entry OHLCV is Redis-backed; live CCXT market data remains in use for open-position monitoring and execution optimization. The shared market scanner's Hedge signal dry-run setting does not disable the Redis Opportunity Pool publisher when a Redis address is configured.

## Enterprise operational controls added

- Opportunity Pool records are schema-versioned as `directional.v1`; Go rejects unknown schema versions and Python verifies snapshot/candidate schema, stage, identity, market type, timestamps, expiry, and screening EMA configuration.
- Go emits a screening-stage candidate only. The candidate carries `requires_python_validation=true`; the Python consumer rejects legacy candidates, config mismatches, expired/future candidates, and snapshot/candidate provenance mismatches.
- EMA uses the same SMA initialization and recursive update as the Python indicator implementation.
- Closed candle validation rejects malformed OHLC, negative/non-finite volume, duplicate or unordered timestamps, excessive candle gaps, stale/future candles, and insufficient history. Zero volume is retained as valid raw data; Python's volume-ratio strategy rule decides whether it is tradable.
- Redis candidate deduplication uses atomic `SET NX PX`. The latest-candidate key is authoritative for Python polling; Pub/Sub is best effort and does not erase the durable candidate on notification failure.
- The worker enforces payload/count limits, scan deadlines, exponential backoff, health TTL and counters. The Opportunity Pool producer retries a failed refresh instead of holding the 60-second success cooldown after a failed attempt.
- Go Redis transport supports optional ACL username/password and TLS (TLS 1.2 minimum). Configure `REDIS_USERNAME`, `REDIS_PASSWORD`, `REDIS_TLS=true`, and optionally `REDIS_TLS_SERVER_NAME` consistently for both Go processes and the Python Redis client. Secrets must be supplied through the deployment secret manager, never committed to config or logs.
- CI now includes Redis-backed atomic claim integration coverage, Go race detection, and `go vet`, in addition to the existing Python and PostgreSQL tests.

These controls improve production readiness but do not by themselves certify an enterprise release. TLS certificate rotation, Redis HA/failover, real exchange OHLCV conformance, load/soak/chaos campaigns, and sandbox execution evidence remain separate acceptance gates.
