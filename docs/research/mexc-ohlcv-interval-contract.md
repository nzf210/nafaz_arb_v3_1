# MEXC OHLCV interval values

## Question

Why were MEXC markets in the Hedge registry and shared orderbook set but missing from the Directional OHLCV opportunity pool?

## Findings

The scanner requests `4h`, `1h`, `15m`, and `5m` candles for every selected venue. MEXC Spot's `/api/v3/klines` contract uses `60m` for one hour, while MEXC Contract K-line uses `Min60`. The adapter previously sent `1h` and `Hour1`, respectively. Those invalid interval values could make the per-venue OHLCV fetch fail, causing the whole snapshot to be omitted.

Official references:

- [MEXC Spot Kline/Candlestick Data](https://mexcdevelop.github.io/apidocs/spot_v3_en/#klinecandlestick-data) lists the Spot endpoint and links the Kline Interval enum; the enum defines `60m` as 60 minutes.
- [MEXC Contract K-line data](https://mexcdevelop.github.io/apidocs/contract_v1_en/#k-line-data) accepts `Min60` and returns timestamped OHLCV arrays.

## Implementation implication

Map internal `1h` to `60m` for Spot and `Min60` for linear contracts. Report failed venue/timeframe fetches as one summarized scanner log entry per pool refresh so remaining adapter or endpoint issues are visible without emitting one log line per market.
