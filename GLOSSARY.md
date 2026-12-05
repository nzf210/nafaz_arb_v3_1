# Nafaz Trading

Terms for the Hedge scanner, Directional strategy, and their shared market data.

## Language

**Hedge-shared directional universe**:
The bounded set of cross-venue Spot and linear USDT Futures markets that the Hedge scanner publishes for Directional evaluation. It supplies symbols and market snapshots; Hedge arbitrage signals and route outcomes remain separate from Directional decisions.

**Directional candidate**:
A venue-specific screening result that still requires Python strategy, risk, and execution validation before it can become an order.
