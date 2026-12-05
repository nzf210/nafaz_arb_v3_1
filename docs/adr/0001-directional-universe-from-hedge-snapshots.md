# Derive Directional symbols from Hedge route-matched assets

Directional uses the Hedge scanner's `MatchResult.MatchedBaseAssets` as its
only default base-asset universe. This list is produced by the Hedge route
matcher from active markets, healthy configured exchanges, and enabled route
policies. It is structural asset selection, not a profitable-arbitrage result:
an asset remains eligible for Directional analysis even when funding/basis
profitability checks reject it or Hedge publishes no arbitrage signal.

For every Hedge-selected base asset, the shared producer publishes available
Directional-eligible Spot and linear USDT Futures market snapshots across all
eligible venues. Directional trusts Hedge's venue-eligibility decision and does not repeat a
minimum-venue-count gate when reading the shared pool. It still applies its own
strategy confirmation (including synchronized signal-candle checks across
candidate venues), data-freshness, account-route, balance, and risk checks.
Static symbol lists and manually configured per-symbol routes are disabled;
the runtime must use `universe_mode: hedge_shared` and derive its symbols and
routes from the active Hedge pool.

The producer must not add assets through an independent top-volume ranking.
When Hedge's route matcher removes a base asset, the active Directional pool
must stop exposing it; when Hedge selects no eligible assets, the active pool
is cleared rather than left to expire on TTL.

The active Redis universe is published as one versioned
`directional.universe.v1` snapshot. Its `assets` object groups market
records by base asset while retaining every exchange, symbol, and market type
record independently. The Go Directional scanner and Python engine consume
this same envelope; the Go scanner flattens its market records only for
strategy evaluation. A single Redis SET with TTL publishes the completed
snapshot atomically. Venue-specific per-market snapshot keys remain lookup
data for execution preflight, not an alternative universe source.
