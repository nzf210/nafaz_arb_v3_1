# Directional Go Scanner — Shared Market Data Architecture (v1)

## Decision

The Hedge Go scanner remains the **single shared market-data producer**.
Directional consumes the normalized market snapshots it publishes to Redis.
Directional does not consume Hedge arbitrage signals, Hedge route decisions, or
strategy-specific Hedge rejection outcomes.

The Hedge scanner's existing fast orderbook polling is preserved for Hedge's
2.5-second freshness contract. Additional common-market books required by
Directional are refreshed by the same scanner process, adapters, and StateStore;
there is no second standalone market-data collector.

## End-to-end flow

1. **Hedge Go scanner / shared producer**
   - Discovers active Spot and linear USDT Futures markets from configured,
     connected CEXs.
   - Maintains the exchange-specific market registry and normalized orderbooks.
   - Preserves Hedge route polling and its existing freshness requirements.
   - Refreshes non-Hedge common-market orderbooks for Directional at a bounded
     10-second cadence.
   - Publishes shared market registry, book, price-reference, and OHLCV
     snapshots to Redis.
2. **Directional Go scanner**
   - Reads the shared OHLCV opportunity pool.
   - Rejects stale, malformed, incomplete, or unsupported market snapshots.
   - Evaluates 4H regime, 1H structure, 15M confirmation, and 5M execution
     reference context.
   - Writes a durable candidate and latest-candidate key; it cannot submit
     exchange orders.
3. **Python Directional engine**
   - Reads the exact same Redis OHLCV snapshot and verifies Go candidate
     provenance, schema, timestamps, timeframe configuration, and market
     eligibility.
   - In `hedge_shared` universe mode, derives symbols and canonical Spot/Futures
     routes from the latest active opportunity pool on every scan.
   - Compares execution venues using the shared Redis orderbooks and 5M candles.
   - Runs portfolio/risk sizing and selects one venue.
   - Re-fetches live 5M candles and the orderbook from the selected venue as a
     final pre-order check. A failed preflight rejects the attempt; there is no
     venue failover for that attempt.
4. **Directional Executor**
   - Executes only after all strategy, eligibility, risk, and live preflight
     checks have passed.
   - Continues to use live exchange APIs for account balances, orders,
     protective stops, reconciliation, and open-position monitoring.

## Market eligibility contract

Eligibility is evaluated separately for each market type:

- Spot LONG: the same active base/quote Spot market must be listed on at least
  two healthy connected CEXs.
- Futures SHORT: the same active linear USDT-settled perpetual market must be
  listed on at least two healthy connected CEXs.

The current shared market descriptor carries exchange, raw symbol, canonical
symbol, base/quote assets, market type, active state, contract multiplier,
reported volume, and discovery timestamp. A canonical ticker match alone is
not sufficient to infer a different market type. Inverse or non-USDT-settled
contracts are not treated as linear USDT Futures.

A shared market-registry record includes the eligible venue count and sorted
eligible exchange names. Each published opportunity and orderbook snapshot
carries the same eligibility metadata. Directional fails closed if its source
snapshot does not show at least two eligible venues for that market type.
At runtime, at least two venues must also pass the active-contract, explicit
balance-parameter, fresh-orderbook, execution-cost, and same-signal-candle
checks before one venue can be selected. A registry count alone is not enough.

## Redis contract

| Key | Purpose | TTL / refresh |
|---|---|---|
| \`directional:markets:registry:v1\` | Active market descriptors and per-market-type eligible venue sets | 20-minute TTL; refresh every 15 minutes |
| \`directional:market:book:{exchange}:{symbol}\` | Normalized bids/asks, best bid/ask, mid-price, timestamp, eligibility | 15-second TTL; publish every 5 seconds |
| \`directional:market:price:{exchange}:{symbol}\` | Best-bid/best-ask-derived mid-price reference and timestamp | 15-second TTL |
| \`directional:opportunity:{exchange}:{symbol}\` | Versioned per-market OHLCV snapshot and eligibility metadata | 2-minute TTL; refresh every 60 seconds |
| \`directional:opportunities:active\` | Bounded pool of cross-venue-eligible OHLCV snapshots | 2-minute TTL; refresh every 60 seconds |
| \`directional:candidates\` | Best-effort candidate notification channel | Pub/Sub |
| \`directional:candidate:{id}\` | Durable idempotent candidate record | Candidate TTL |
| \`directional:candidate:latest:{exchange}:{symbol}\` | Authoritative latest candidate for Python polling | Candidate TTL |

The OHLCV opportunity schema remains \`directional.v1\`. It contains closed
4H/1H/15M/5M candles, source exchange and canonical symbol, snapshot timestamp,
Hedge route metadata (descriptive only), and eligible venue count/names.
Strategy-specific Hedge rejection is never a Directional exclusion reason.
The Python runtime can follow this bounded Hedge-shared universe or use an
explicitly configured symbol list; `hedge_shared` is the configuration-template
default and the fallback for older enabled configs that do not declare a mode.

## Cadence and bounded load

| Data path | Cadence |
|---|---|
| Market discovery / registry | 15 minutes |
| OHLCV snapshot pool | 60 seconds |
| Hedge route orderbooks | Existing fast polling; do not weaken Hedge freshness |
| Additional Directional common-market orderbooks | 10 seconds |
| Shared Redis orderbook publication | 5 seconds; 15-second TTL |
| Go Directional candidate scan | 2 seconds by default |
| Python Directional evaluation loop | 60 seconds configured; candidate polling may be sooner |

The producer selects the top 20 common assets per market type using aggregated
reported 24-hour volume across eligible venues. It then includes the market
records from every eligible CEX for each selected asset. This keeps the pool
bounded while ensuring venue comparisons are based on the same selected asset
universe, rather than independently truncating each CEX and accidentally
omitting a comparison venue.

The producer uses bounded concurrency and the exchange adapters' configured
rate limits. If data is missing, stale, future-dated, crossed, or malformed,
the relevant snapshot is not published or consumed.

## Execution-price integrity

Shared orderbooks are used for venue ranking, not as an unconditional order
price. Immediately before entry, the selected CEX is queried again for current
5M candles and orderbook. The preflight re-runs the configured spread,
slippage, depth, and urgency rules. If it fails, Directional rejects the
attempt and does not try a second CEX for the same signal.

The current implementation's fee and market-constraint values remain sourced
from the configured exchange market metadata and fee configuration. Fee
schedule refresh, authenticated account-specific fee discovery, and exchange
conformance tests remain explicit follow-up acceptance items where the
configured adapter cannot establish them reliably.

## Runtime composition and safety

The default Compose stack starts the Hedge scanner, Directional Go scanner,
Python executor, Redis, and PostgreSQL. Directional trading remains disabled
by default in \`configs/directional_v1.yaml\`. The Go Directional scanner is
analysis-only and refuses non-dry-run operation.

No live orders, production credentials, VPS deployment, or merge are
authorized by this architecture change. Sandbox acceptance, rate-limit soak
tests, Redis failure tests, exchange OHLCV/orderbook conformance tests, and
reviewed release approval remain required before production use.
