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