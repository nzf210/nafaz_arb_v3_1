# Directional Go Scanner — Shared Market Data Architecture (v1)

## Decision

The Hedge Go scanner remains the **single shared market-data producer and
asset-universe authority**. Directional's allowed base-asset universe is
exactly the Hedge route matcher's `MatchedBaseAssets` set. This is structural
market/route selection, not a profitable-arbitrage signal: a selected asset
remains available to Directional even when Hedge's funding/basis profitability
checks reject it or publish no arbitrage signal. Directional does not consume
Hedge arbitrage signals or Hedge profitability/rejection outcomes.

The Hedge scanner's existing fast orderbook polling is preserved for Hedge's
2.5-second freshness contract. Additional books for Hedge-selected assets that
are not already streamed/polled by Hedge are refreshed by the same scanner
process, adapters, and StateStore; there is no second standalone market-data
collector.

## End-to-end flow

1. **Hedge Go scanner / shared producer**
   - Discovers active Spot and linear USDT Futures markets from configured,
     connected CEXs.
   - Maintains the exchange-specific market registry and normalized orderbooks.
   - Preserves Hedge route polling and its existing freshness requirements.
   - Uses Hedge route-matcher `MatchedBaseAssets` as the only Directional
     symbol allowlist; selection is independent of funding/basis profitability.
   - Publishes OHLCV snapshots only for those selected bases, including every
     independently eligible venue/market type for each selected asset.
2. **Directional Go scanner**
   - Reads the shared OHLCV opportunity pool.
   - Rejects stale, malformed, incomplete, or unsupported market snapshots.
   - Evaluates 4H regime, 1H structure, 15M confirmation, and 5M execution
     reference context.
   - Writes a durable candidate and latest-candidate key; it cannot submit
     exchange orders.
3. **Python Directional engine**
   - Reads the exact same Redis OHLCV snapshot and verifies Go candidate
     provenance, schema, snapshot freshness/identity, and timeframe
     configuration. Strategy-level synchronized signal-candle confirmation
     remains separate from Hedge's asset/venue eligibility decision.
   - In mandatory `hedge_shared` universe mode, derives symbols and canonical
     Spot/Futures routes only from the latest active Hedge-selected pool on
     every scan; static symbols and manual per-symbol routes are rejected.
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

The two-venue rule for *signals* is controlled by `min_venues` in
`configs/directional_v1.yaml` (default 2). Setting it to 1 is an explicit
single-venue opt-out that disables cross-venue confirmation; the market
eligibility rule above still requires the asset to be listed on at least two
healthy connected CEXs.

A shared market-registry record includes the eligible venue count and sorted
eligible exchange names. The OHLCV pool includes every active venue/market
record for Hedge-selected assets, including a one-venue record, so the Go
Directional scanner can still screen and predict direction for that asset.
Venue eligibility is decided by Hedge and is not recounted or revalidated
by Directional or Python Executor. Directional's separate strategy
confirmation requires valid synchronized signals from its candidate venues
for the same signal candle; this is a strategy-correctness check, not a second
Hedge venue-eligibility gate. Data freshness, account-route, balance, risk,
execution-cost, and live order preflight checks remain in force.

## Redis contract

| Key | Purpose | TTL / refresh |
|---|---|---|
| \`directional:markets:registry:v1\` | Active market descriptors and per-market-type eligible venue sets | 20-minute TTL; refresh every 15 minutes |
| \`directional:market:book:{exchange}:{symbol}\` | Normalized bids/asks, best bid/ask, mid-price, timestamp, eligibility | 15-second TTL; publish every 5 seconds |
| \`directional:market:price:{exchange}:{symbol}\` | Best-bid/best-ask-derived mid-price reference and timestamp | 15-second TTL |
| \`directional:opportunity:{exchange}:{symbol}\` | Versioned per-market OHLCV snapshot and eligibility metadata | 2-minute TTL; refresh every 60 seconds |
| \\`directional:opportunities:active\\` | One versioned `directional.universe.v1` envelope grouped by base asset; each asset retains all exchange/market OHLCV records | 2-minute TTL; refresh every 60 seconds |
| \`directional:candidates\` | Best-effort candidate notification channel | Pub/Sub |
| \`directional:candidate:{id}\` | Durable idempotent candidate record | Candidate TTL |
| \`directional:candidate:latest:{exchange}:{symbol}\` | Authoritative latest candidate for Python polling | Candidate TTL |

The active universe key is a single `directional.universe.v1` envelope
containing `version`, `generated_at_ms`, `status`, `market_count`, and an
`assets` object keyed by base asset. Each `assets[BASE]` value is a list of
the existing `directional.v1` market records, preserving each exchange,
canonical symbol, market type, snapshot timestamp, and closed 4H/1H/15M/5M
candles. This groups the selected universe without collapsing distinct venue
or market records. The Go Directional scanner validates the envelope and
flattens the market records for strategy evaluation; Python derives its asset
and route list from the same grouped snapshot.

The producer publishes the complete envelope with one Redis SET+TTL operation,
so consumers never observe a partially assembled universe. Empty or failed
universe construction clears the active key. Per-market
`directional:opportunity:{exchange}:{symbol}` keys remain as data lookups for
Python's venue-specific preflight; they are not a second asset-universe
authority. Every record in the active envelope must belong to a base asset in
Hedge's current `MatchedBaseAssets` set. Hedge funding/basis profitability
rejection is never a Directional exclusion reason. Static `configured`
universes and per-symbol route overrides are rejected by the enabled runtime.

## Cadence and bounded load

| Data path | Cadence |
|---|---|
| Market discovery / registry | 15 minutes |
| OHLCV snapshot pool | 60 seconds |
| Hedge route orderbooks | Existing fast polling; do not weaken Hedge freshness |
| Additional orderbooks for Hedge-selected Directional assets | 10 seconds |
| Shared Redis orderbook publication | 5 seconds; 60-second TTL (producer discards above 45 seconds) |
| Go Directional candidate scan | 2 seconds by default |
| Python Directional evaluation loop | 60 seconds configured; candidate polling may be sooner |

The producer does not independently rank or add a top-20 market universe for
Directional. It takes the base assets selected by Hedge's route matcher and
includes all Directional-eligible venue/market records for those bases. This
prevents Directional from scanning assets that Hedge did not select while
preserving assets whose Hedge funding/basis result is not profitable. The pool
is not silently truncated: it must fit the Directional consumer safety limits
of 1,000 records and 8 MiB. If either limit is exceeded, the active pool is
cleared and Directional fails closed; deployment requires confirming the live
Hedge-selected universe fits these limits. Hedge matching therefore filters
base assets whose weakest venue's 24h volume is below the profiles'
`min_volume_24h_usdt` before route matching, keeping the universe within the
entry limit when a venue lists many illiquid pairs. Bases with no reported
volume data are retained (fail-open).

The producer uses bounded concurrency and the exchange adapters' configured
rate limits. If data is missing, stale, future-dated, crossed, or malformed,
the relevant snapshot is not published or consumed.

## Execution-price integrity

Shared orderbooks are used for venue ranking, not as an unconditional order
price. Immediately before entry, the selected CEX is queried again for current
5M candles and orderbook. The preflight re-runs the configured spread,
slippage, depth, and urgency rules. If it fails, Directional rejects the
attempt and does not try a second CEX for the same signal.

Two execution-side behaviours are explicit operator knobs, both defaulted to
the previous behaviour:

- `execution_5m.entry_liquidity_mode` (`passive` | `market`). `passive` takes
  liquidity only when the 5M urgency score clears `market_urgency_threshold`
  and otherwise rests a postOnly limit at the near touch. Production never
  filled under `passive`: the entry rested away from the market on a breakout
  and was cancelled after the fill window. `market` takes the touch whenever
  the spread, slippage, and depth guards pass; the urgency score is still
  computed and reported.
- `execution_5m.max_orderbook_age_ms` bounds how old the shared scanner book
  may be before the plan is rejected (default 15000; the producer republishes
  every 5 seconds).

A preflight read failure is not a strategy rejection. When the preflight
cannot obtain venue data (`execution_data_unavailable`, for example MEXC
rate-limit code 510), the executor keeps the plan that already passed the
identical guards on the shared snapshot and records
`<market>_preflight_data_unavailable_fallback`. Hard preflight rejects
(spread, slippage, depth, chase distance) still block the entry.

Protective stops are venue trigger orders, and the placement echo is never
treated as proof. MEXC swap returns only the plan-order id, so the adapter
reads the trigger order back from the plan-order list; OKX algo orders are
read with `stop: true`. If the trigger order cannot be observed as open,
reduce-only, and at the expected trigger price, the entry is emergency-closed
instead of left unprotected.

Every close path shares one accounting module. A verified close records a
`directional_pnl_events` row and populates `realized_pnl_usdt`, `exit_fee_usdt`,
and `last_exit_price`; without a trustworthy exit price the position is left
`INCOMPLETE` with an explicit `EMERGENCY_CLOSE_PNL_UNAVAILABLE` event rather
than a NULL PnL and no audit trail.

Cash Spot entries snapshot the base-currency balance first so the bot never
sells pre-existing holdings. OKX, Bybit, and MEXC omit assets with a zero
balance from the totals map, so an absent base is read as zero holdings, not as
a snapshot failure; the baseline still fails closed if the balance later drops
below it. Because MEXC cash spot does not declare trigger-price stops, the
runner skips that venue for Spot LONG (`spot_protection_unsupported:<exchange>`)
and the executor refuses any Spot entry on a market that cannot hold a
trigger stop (`protective_stop_unsupported`) instead of entering unprotected.

Every client order id — entry, initial stop, TP1 restore, and trailing stop —
is generated by `directional_order_ids.new_client_order_id`: alphanumeric only
and at most 32 characters. OKX rejects anything else with `sCode 51000`, so
hyphenated or position-id-based ids must not be reintroduced.

The OKX algo read-back retries a "not found" answer (51603) for the same window
the MEXC plan list does: the venue indexes a freshly placed trigger order a
moment after the placement echo, and a single immediate read can deny a live
stop. On the spot close side, a fee or rounding residue below one tradable
amount step (the ENA close left 0.00064 ENA against a 0.01 precision) is
recorded as already flat instead of keeping the close unverified forever, and
an uncertain emergency close always leaves an `EMERGENCY_CLOSE_UNCERTAIN`
event instead of a silent halt.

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
