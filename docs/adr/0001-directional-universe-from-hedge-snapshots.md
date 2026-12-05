# Derive Directional symbols from the Hedge-shared pool

Directional uses the Hedge scanner's bounded, cross-venue market-data pool as its default symbol universe, including when an older enabled config does not declare a universe mode. This removes a duplicated static symbol list while preserving Directional's own strategy decisions and its requirement for two eligible venues with the same signal-candle timestamp. A configured symbol list remains available with `universe_mode: configured` as an explicit override for controlled campaigns.

The trade-off is that changes to the Hedge-selected top-20 common markets can change which assets Directional evaluates. Account routes, balance parameters, risk limits, and venue-level eligibility still gate execution.
