# OKX public orderbook WebSocket for the hedge scanner

Date checked: 2026-12-05

## Question

Can the hedge scanner replace high-latency REST orderbook polling with an OKX public stream, and which channel/endpoint is appropriate for a small active symbol universe?

## Findings

- OKX recommends WebSocket for real-time market data. The public production endpoint is `wss://ws.okx.com/ws/v5/public` (standard TLS port 443). OKX announced that public internet connections on port 8443 stopped working on 2026-10-31. [OKX API guide](https://www.okx.com/docs-v5/en/), [OKX API change log](https://www.okx.com/docs-v5/log_en/)
- `books5` provides an initial five-level snapshot and subsequent snapshots when its top-five book changes, at a 100 ms channel cadence. Quiet symbols can have no update for an extended period; snapshot channels may be resent after about 60 seconds. The stream must therefore be limited to liquid symbols, and the scanner must fail closed when the stream is disconnected or too old. [OKX API guide](https://www.okx.com/docs-v5/en/)
- `books5` is a snapshot channel, so the consumer replaces the full local book on every data event; it does not apply incremental deltas. The five levels must still be checked for usable depth by the evaluator.
- OKX currently supports both spot instruments and USDT perpetual swap instruments on the public channel. Instrument identifiers are the existing adapter's raw symbols (`BASE-USDT` and `BASE-USDT-SWAP`).

## Repository implications

- Existing scanner has only REST `FetchOrderBook` methods; `ws_url` is configured but unused.
- Existing scanner rejects books older than 2,500 ms. Do not weaken this gate to mask delayed collection. Stream updates should carry local receive time for freshness, while exchange event time should remain available for diagnostics.
- The active symbol universe must come from the Hedge route matcher's `PollingTargets`; do not hard-code a symbol allowlist. Refresh the OKX subscription only when that matched set changes, and batch requests to stay below OKX's per-connection subscription request rate.
- MEXC remains enabled in the scanner config and is still polled through REST. A separate MEXC stream integration needs both spot protobuf depth parsing and futures snapshot/version continuity handling before it can replace REST safely. [MEXC Spot WebSocket API](https://mexcdevelop.github.io/apidocs/spot_v3_en/), [MEXC Contract WebSocket API](https://mexcdevelop.github.io/apidocs/contract_v1_en/)

## Caveats

- OKX may suppress unchanged snapshots, so this design's 2.5-second freshness guard intentionally makes quiet books ineligible. No snapshot feed can guarantee an executable quote merely because the connection itself remains alive.
- `books5` depth can be insufficient for a target notional in some markets; the existing VWAP/depth validation must reject insufficient books.
- MEXC Spot and Futures use different stream formats and continuity rules. This implementation does not claim to stream MEXC books; its REST timeouts remain a known feed-quality issue.

## VPS monitoring follow-up

- A 30-minute observation of revision `a45df5b` on 2026-12-05 found all five `_2` stack containers running with zero restarts/OOMs. The OKX `books5` stream still logged repeated `unexpected EOF` reconnects; eight were observed in the 32-minute scanner-log window. Health snapshots covered 555 books, with 20–555 older than the scanner's 2,500 ms freshness threshold and a maximum age of 79,693 ms.
- A read-only follow-up through 12:17 UTC found nine more EOF reconnects in 15 minutes. The newest health snapshots again showed up to all 555 books over the 2,500 ms threshold, with maximum age 79,782 ms. The issue therefore persisted beyond the requested 30-minute window.
- A further read-only check through 12:24 UTC found seven EOFs in 10 minutes. Health remained intermittent: the window ranged from zero to 555 books over 2,500 ms; its latest snapshot was better (35 over 2,500 ms, none over 15,000 ms), but this does not establish sustained recovery.
- The Go adapter increases reconnect backoff after each failed session but did not reset it after receiving valid snapshots. This does not explain the peer's `unexpected EOF`, but it can extend data gaps after recovered sessions. A local regression test reproduced the growing delay; a local uncommitted change now resets the backoff after a valid snapshot.
- OKX's keepalive guidance says to send text `ping` after an idle interval shorter than 30 seconds and expect `pong` within the next interval. The adapter currently sends `ping` every 20 seconds regardless of inbound traffic and does not enforce a `pong` timeout. This remains a separate investigation item; the monitor alone does not establish it as the cause of EOFs. [OKX API guide](https://www.okx.com/docs-v5/en/)
- At the end of the monitor, the Go Directional scanner health key was `healthy`; its cumulative Redis metrics since startup showed 140 candidate writes and 140 Pub/Sub notifications. PostgreSQL had no signal-audit or trade-execution rows in the 32-minute window. This confirms scanner candidate publication, not a completed downstream trade.
