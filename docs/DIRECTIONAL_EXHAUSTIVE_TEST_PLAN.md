# Directional v1 — Comprehensive Test Coverage Matrix

**Scope:** Directional-only branch and isolated non-production environments. This plan does not authorize live trading, production credentials, VPS access, merge, or deployment.

**Purpose:** Define the test inventory required before Directional can be considered release-candidate ready. “All tests” means all identified requirements, boundaries, failure paths, supported venue/product combinations, and recovery paths in this matrix—not a mathematical guarantee over every possible market state or every exchange implementation.

## Result vocabulary

Every case must be reported as exactly one of:

- `PASS`: executed; observed result matched its assertion.
- `FAIL`: executed; assertion failed.
- `BLOCKED`: cannot execute because a dependency, environment, fixture, or safe test account is unavailable.
- `NOT RUN`: defined but not executed.
- `NOT APPLICABLE`: documented reason shows the case is outside the supported v1 scope.

A test is not PASS because code exists, CI is green, a fake adapter returned a value, or a runbook describes the steps. Every PASS must retain the commit SHA, test command, environment class, test ID, and result artifact. Never include credentials, signed requests, or account identifiers in artifacts.

## Safety and execution boundaries

1. CI and deterministic tests use fakes, local services, and disposable databases only.
2. Exchange integration tests use exchange-provided sandbox/testnet endpoints and test-only credentials. Disable withdrawals and keep production credentials absent from the process environment.
3. Test allocation is capped at the configured sandbox budget; assert the aggregate cap across venues before every order scenario.
4. No test may silently fall back from sandbox to production. Assert sandbox endpoint/mode before client creation and fail closed if it cannot be proven.
5. Do not run destructive schema, load, chaos, or order tests against production services.
6. A test that cannot be executed safely is BLOCKED, not simulated as PASS.
7. Automatic Futures SHORT child-hedge orchestration is deferred in v1 and must remain NOT APPLICABLE until its trigger, hedge ratio, shared risk budget, and linked exit semantics are specified.

## Test inventory

### A. Configuration, startup, and mode isolation

| ID | Required scenario | Expected result |
|---|---|---|
| CFG-001 | Directional disabled by default | No Directional runtime or worker starts |
| CFG-002 | Explicit enable with sandbox false/unset/invalid | Startup fails closed |
| CFG-003 | Sandbox true with dry-run true | Reject incompatible execution mode |
| CFG-004 | Missing/invalid YAML, wrong types, unknown enum | Clear validation error; no runtime |
| CFG-005 | Missing Spot route, missing Futures route, unknown venue | Startup rejects incomplete routes |
| CFG-006 | `spot_long: auto` with no eligible Spot account | No order; explicit skip reason |
| CFG-007 | `spot_long: auto` with multiple eligible accounts | Candidate set contains configured supported Spot venues |
| CFG-008 | Invalid risk, allocation, fee, buffer, precision, or symbol values | Reject invalid configuration |
| CFG-009 | Missing PostgreSQL, Redis, or required schema | Startup fails closed |
| CFG-010 | Directional Python runtime startup | No Hedge/arbitrage strategy consumer is instantiated; the separate Hedge Go scanner may run only as the shared market-data producer |
| CFG-011 | SIGINT, SIGTERM, worker exception | Workers stop cleanly; open positions remain protected/reconcilable |
| CFG-012 | Secret absent, malformed, or partial | No credential leakage; affected venue unavailable |
| CFG-013 | Static symbols, per-symbol routes, or `universe_mode: configured` supplied | Enabled config is rejected; Hedge-shared universe is mandatory |

### B. Market data, candle integrity, indicators, and regime

| ID | Required scenario | Expected result |
|---|---|---|
| MD-001 | Valid closed 4H/1H/15M candles | Deterministic evaluation |
| MD-002 | Current/incomplete candle included | Incomplete candle excluded |
| MD-003 | Empty, short, missing, duplicated, or out-of-order OHLCV | Reject data; no signal |
| MD-004 | NaN, infinity, zero/negative prices, invalid OHLC envelope | Reject data; no signal |
| MD-005 | Stale candles/ticker and future timestamps | Reject stale/invalid data |
| MD-006 | Exchange timeout, rate limit, 5xx, malformed payload | No signal; bounded retry/backoff |
| MD-007 | Volume zero, missing, extreme, or inconsistent | Fail closed or explicit documented handling |
| MD-008 | Indicator warm-up boundaries and insufficient history | No premature signal |
| MD-009 | EMA/ADX/ATR/slope/volume threshold exact-boundary cases | Correct inclusive/exclusive behavior |
| MD-010 | Every supported regime and transition between regimes | Correct regime classification |
| MD-011 | Swing high/low absent, equal, inverted, or non-finite | Reject invalid structure |
| MD-012 | Same candle evaluated repeatedly | Stable signal identity; no duplicate entry |
| MD-013 | Redis snapshot contains only `closed=true` candles | Python retains the newest closed candle; CCXT raw OHLCV still drops its potentially-forming final row |

### C. Signal semantics and strategy rules

| ID | Required scenario | Expected result |
|---|---|---|
| SIG-001 | Valid Spot LONG in supported bullish regimes | Spot LONG candidate only |
| SIG-002 | Valid Futures SHORT in supported bearish regimes | Futures SHORT candidate only |
| SIG-003 | Wrong-side regime, weak confirmation, insufficient reward/risk | No entry |
| SIG-004 | Conflicting timeframes or contradictory confirmations | No entry |
| SIG-005 | Invalid/late signal timestamp or duplicate candle identity | Reject or deduplicate |
| SIG-006 | Stop/TP ordering invalid; zero/negative levels | Reject signal |
| SIG-007 | Symbol mapping mismatch across Spot and perpetual markets | Reject route |
| SIG-008 | Signal replay after restart | Durable claim prevents duplicate execution |
| SIG-009 | Signal expires before order submission | No stale order |
| SIG-010 | Multiple symbols signal simultaneously | Enforce portfolio/risk concurrency limits |

### D. Spot best-CEX selection and venue routing

| ID | Required scenario | Expected result |
|---|---|---|
| SPOT-001 | Multiple eligible venues with distinct total costs | Select lowest valid total execution cost |
| SPOT-002 | Exactly one selected venue | Exactly one BUY submission; all others skipped |
| SPOT-003 | Equal candidate scores | Deterministic tie-break; exactly one venue |
| SPOT-004 | Best venue below depth/minimum/market constraints | Exclude it; optimize among remaining eligible venues |
| SPOT-005 | All venues ineligible or optimizer rejects all | No BUY; do not open opposite Futures SHORT for same bullish signal |
| SPOT-006 | Selected venue submission rejected | No failover to another venue |
| SPOT-007 | Selected venue submission times out/unknown | No failover; reconcile before any new entry |
| SPOT-008 | Selected venue disconnects before submission | No unsafe fallback; explicit skip |
| SPOT-009 | Fees, spread, slippage, depth, premium vary by venue | Score reflects every configured cost input |
| SPOT-010 | Missing/NaN/negative cost or depth input | Candidate rejected |
| SPOT-011 | Candidate market data has different timestamps | Reject stale/incomparable candidates |
| SPOT-012 | Duplicate scan/signal across concurrent workers | One durable claim and at most one order |
| SPOT-013 | Spot account balance or available quote changes during selection | Recheck risk/balance before submission |
| SPOT-014 | Every supported CEX Spot adapter | Contract-level tests plus sandbox verification per supported venue |

### E. Futures SHORT, collateral, sizing, and margin

| ID | Required scenario | Expected result |
|---|---|---|
| FUT-001 | Valid free-USDT collateral | Size within risk, allocation, and configured margin cap |
| FUT-002 | Missing, null, negative, NaN, or infinite free collateral | Fail closed; no order |
| FUT-003 | Zero/near-zero collateral and collateral changes | Skip or reduce size safely |
| FUT-004 | Margin buffer null, zero, boundary, and invalid values | Configuration policy enforced; no hidden default |
| FUT-005 | Exchange leverage/initial-margin tier differs from 1x floor | Sandbox verification required; no assumption of guaranteed margin |
| FUT-006 | Cross/isolated mode mismatch or unsupported margin mode | Reject before order |
| FUT-007 | Contract size, lot step, tick size, min quantity/notional | Correct conversion and rounding; never exceed risk |
| FUT-008 | Funding positive, negative, missing, or extreme | Correct accounting/guard behavior |
| FUT-009 | Exchange liquidation/margin response unavailable | Fail closed |
| FUT-010 | Multiple Futures venues and simultaneous signals | Per-venue collateral plus portfolio budget enforced |
| FUT-011 | Futures SHORT entry rejected or unknown | Emergency/reconciliation policy; no duplicate submission |
| FUT-012 | Every supported perpetual venue/product | Contract tests plus sandbox margin and position verification |

### F. Order adapter and execution lifecycle

| ID | Required scenario | Expected result |
|---|---|---|
| ORD-001 | Market and limit order valid path | Normalized order state and identifiers |
| ORD-002 | Exchange rejects order / invalid precision / insufficient funds | Safe failure; no false position |
| ORD-003 | Immediate full fill | Persist fill and position exactly once |
| ORD-004 | Partial fill then remainder open | Track filled and remaining quantity correctly |
| ORD-005 | Partial fill then cancel | Position reflects actual fill only |
| ORD-006 | Timeout before response / timeout after accepted order | Submission marked unknown; reconcile by client/order ID |
| ORD-007 | Duplicate client order ID / repeated request | Idempotent; no duplicate exposure |
| ORD-008 | Cancel response ambiguous or order still open | Do not assume cancellation |
| ORD-009 | Out-of-order, duplicate, or stale order updates | State machine rejects regression/duplicates |
| ORD-010 | Exchange returns malformed or missing order fields | Fail closed and preserve diagnostics |
| ORD-011 | Rate limit, network reset, 5xx, clock skew | Bounded retry; no unsafe repeated create-order |
| ORD-012 | Fees in quote, base, or third-party currency | Normalize correctly or mark PnL incomplete |
| ORD-013 | Contract multiplier and amount precision | Correct base quantity and contract conversion |
| ORD-014 | Reduce-only close on Futures | Cannot increase/reverse exposure |
| ORD-015 | Spot close quantity with pre-entry balance | Does not sell unrelated pre-existing inventory |
| ORD-016 | Every supported venue adapter | Contract tests plus sandbox order round-trip |

### G. Protective orders, exits, and position lifecycle

| ID | Required scenario | Expected result |
|---|---|---|
| PRO-001 | Stop placement supported and verified | Side, quantity, trigger, reduce-only, status match |
| PRO-002 | Trigger feature unsupported | Fail closed; position not marked protected |
| PRO-003 | Stop order missing, wrong side/size/trigger, or terminal | Emergency state and entry halt |
| PRO-004 | Stop placement rejected or times out | Emergency state; reconcile unknown stop |
| PRO-005 | Cancel old stop fails or remains open | Do not reduce position unsafely |
| PRO-006 | TP1 partial fill | Update residual size and replace/verify stop before protected status |
| PRO-007 | TP2/full exit | Close only verified remaining quantity |
| PRO-008 | Trailing stop candidate improves | Stop tightens only |
| PRO-009 | Trailing stop candidate worsens | Existing stop retained |
| PRO-010 | Thesis invalidation / stop hit | Close and verify flat |
| PRO-011 | Exit partially fills, rejects, or times out | Residual remains protected/emergency and reconciled |
| PRO-012 | Duplicate exit event | No duplicate close order |
| PRO-013 | Position already flat at exchange | No additional close; local state reconciled |
| PRO-014 | Kill switch enabled while positions open | Block entries; continue monitoring, reconcile, and exits |
| PRO-015 | Every supported market type and venue stop semantics | Sandbox verification of exchange-side trigger and close behavior |

### H. Risk, allocation, and portfolio controls

| ID | Required scenario | Expected result |
|---|---|---|
| RSK-001 | Risk sizing exact boundary and rounding | Actual risk does not exceed configured cap |
| RSK-002 | Allocation cap across all venues | Aggregate notional remains within cap |
| RSK-003 | Daily loss at, below, and above limit | Block entries at configured threshold |
| RSK-004 | Portfolio risk cap with concurrent positions | Atomic budget reservation prevents oversubscription |
| RSK-005 | Balance snapshot stale or inconsistent | Reject entry |
| RSK-006 | Exchange minimum order exceeds risk budget | Skip; do not inflate size |
| RSK-007 | Fee/slippage/stop buffer changes | Size remains within all risk limits |
| RSK-008 | Redis kill switch true, unreadable, or unavailable | Block entries fail closed |
| RSK-009 | Risk reservation succeeds but order fails | Reservation released/reconciled exactly once |
| RSK-010 | Crash between reservation, submission, fill, and persistence | Recovery restores conservative exposure/budget state |

### I. Persistence, idempotency, concurrency, and migrations

| ID | Required scenario | Expected result |
|---|---|---|
| DB-001 | Fresh schema and repeated migration | Idempotent migration |
| DB-002 | Existing schema upgrade and rollback failure | No silent partial migration |
| DB-003 | Concurrent signal claims | Exactly one claim succeeds |
| DB-004 | Concurrent portfolio budget reservations | No oversubscription |
| DB-005 | Duplicate order/position/event writes | Idempotent updates |
| DB-006 | DB disconnect, deadlock, serialization failure | Bounded retry or fail closed |
| DB-007 | Commit failure after exchange accepts order | Unknown/emergency state and reconciliation |
| DB-008 | Process crash during transaction | No orphaned false-closed state |
| DB-009 | Unique constraints, nullability, invalid enum/state | Database rejects invalid data |
| DB-010 | Large history and pagination | Bounded memory and complete pagination |
| DB-011 | PostgreSQL supported version and transaction isolation | Explicit compatibility verification |
| DB-012 | Redis restart/flush/network partition | Entries blocked; recovery reconciles before re-enable |

### J. Recovery, reconciliation, and fault injection

| ID | Required scenario | Expected result |
|---|---|---|
| REC-001 | Restart with protected open position and stop | Position and stop reconciled |
| REC-002 | Exchange position exists but DB row missing | Quarantine/emergency; no new entry |
| REC-003 | DB position exists but exchange is flat | Reconcile safely; no duplicate close |
| REC-004 | Exchange stop exists but local stop ID missing | Discover and verify stop |
| REC-005 | Local stop exists but exchange stop missing | Emergency and halt entries |
| REC-006 | Unknown entry order after restart | Resolve before retry or new entry |
| REC-007 | Partial fill before crash | Recover exact filled and residual quantity |
| REC-008 | DB unavailable after exchange fill | Durable uncertainty; reconcile on recovery |
| REC-009 | Exchange disconnect during monitor/exit | Retry/reconcile without duplicate orders |
| REC-010 | Redis unavailable while open positions exist | Entry halt; exit/recovery policy remains safe |
| REC-011 | Worker dies during stop update or close | Restart resumes from durable state |
| REC-012 | Kill switch activation and recovery | Manual/defined release only after invariants hold |
| REC-013 | Repeated restart/reconciliation | Idempotent; no duplicate orders/events |
| REC-014 | Clock skew, delayed responses, out-of-order events | Conservative reconciliation |

### K. Backtesting, research validity, and paper trading

| ID | Required scenario | Expected result |
|---|---|---|
| BT-001 | Historical candle ingestion and integrity | Chronological, gap-aware validated dataset |
| BT-002 | Strategy signal generation from raw history | Same production strategy rules; no manually selected signals |
| BT-003 | No look-ahead / no future candle leakage | Signal only uses information available at decision time |
| BT-004 | Stop and target in same OHLC bar | Conservative stop-first assumption |
| BT-005 | Fees, spread, slippage, funding, lot/minimums | Venue-specific conservative costs included |
| BT-006 | TP1, TP2, trailing, thesis invalidation | Lifecycle parity with execution logic |
| BT-007 | Daily loss, portfolio risk, allocation and concurrency | Portfolio-level constraints enforced |
| BT-008 | Train/validation/test split by time | No random leakage |
| BT-009 | Walk-forward and out-of-sample | Report each fold and aggregate metrics |
| BT-010 | Parameter sensitivity and regime segmentation | Stability and failure zones reported |
| BT-011 | Drawdown, win rate, profit factor, expectancy, net PnL | Reproducible metrics after all costs |
| BT-012 | Survivorship, delisting, missing data, exchange outages | Bias and exclusions disclosed |
| BT-013 | LONG and SHORT results are evaluated independently | Per-side trade count, win rate, profit factor, net expectancy, and net PnL are reported |
| BT-014 | Stop occurs before TP1 versus after TP1 | Pre-TP1 stop-out proxy is counted separately; trailing stop after TP1 is excluded |
| BT-015 | Walk-forward fold aggregation | Only test-window trades contribute to pooled out-of-sample LONG/SHORT metrics |
| PT-001 | Paper mode uses simulated broker, never live order adapter | No exchange order endpoint reachable |
| PT-002 | 30 consecutive calendar days | Continuous timestamped evidence |
| PT-003 | At least 100 closed simulated positions | All trades and skips auditable |
| PT-004 | Restart, disconnect, duplicate signal, stop/exit failures | Fault campaign evidence retained |
| PT-005 | Compare expected vs observed simulated fills/costs | Slippage model calibrated; deviations reported |

### L. Security, observability, and resource resilience

| ID | Required scenario | Expected result |
|---|---|---|
| SEC-001 | Secrets absent from logs, exceptions, artifacts, and DB events | Redaction verified |
| SEC-002 | Production credentials accidentally present in sandbox job | Job refuses to start |
| SEC-003 | Sandbox endpoint not provable | Job refuses to start |
| SEC-004 | API permissions include withdrawal | Preflight rejects/flags; withdrawal never invoked |
| SEC-005 | Invalid TLS, DNS, proxy, or endpoint configuration | Fail closed |
| OBS-001 | Every skip, order transition, protection, reconciliation event | Structured correlation IDs and reason codes |
| OBS-002 | Metrics/logging backend unavailable | Trading safety unaffected; no fail-open |
| RES-001 | Repeated exchange errors and rate limits | Backoff/circuit breaker bounds load |
| RES-002 | High symbols/venues/positions count | Bounded concurrency and memory |
| RES-003 | Long-running worker and resource exhaustion | Detectable failure and safe shutdown |
| RES-004 | Database/Redis/exchange latency spikes | No duplicate orders; entry safety preserved |

### M. Go scanner and cross-component contracts

| ID | Required scenario | Expected result |
|---|---|---|
| GO-001 | Each adapter: OKX, Bybit, MEXC valid and malformed responses | Normalized or rejected deterministically |
| GO-002 | Symbol normalization Spot vs linear perpetual | No market-type collision |
| GO-003 | Market discovery, delisting, refresh, empty market set | Registry reflects active market universe |
| GO-004 | Rate limiter, circuit breaker, retry, jitter boundaries | Bounded request behavior |
| GO-005 | Stale/missing books and funding data | No invalid route |
| GO-006 | Cross-CEX route building and matrix evaluation | Correct route and cost math |
| GO-007 | Redis publish, dedupe, cooldown, malformed payload | Idempotent and observable |
| GO-008 | Python consumer contract/schema compatibility | Reject incompatible schema; preserve valid fields |
| GO-009 | Randomized/fuzz inputs for symbol, payload, and book normalization | No panic; invalid input rejected |
| GO-010 | Every supported exchange adapter contract | Same conformance suite applied to all adapters |

## Test techniques required

- Unit tests for deterministic functions and state transitions.
- Integration tests with disposable PostgreSQL and Redis.
- Contract tests for every exchange adapter and market type.
- Sandbox tests for actual exchange-specific order, stop, position, collateral, and recovery semantics.
- Property-based tests for numeric boundaries, rounding, state invariants, and normalization.
- Fuzz tests for untrusted exchange payloads, symbols, and serialized messages.
- Concurrency tests for signal claims, budget reservation, and duplicate execution.
- Fault-injection tests for timeout, disconnect, crash, partial persistence, and restart.
- Historical backtest, walk-forward, out-of-sample, and paper-trading campaigns.
- Security checks for secret leakage and sandbox-only endpoint enforcement.

## Release acceptance gates

A release candidate is not accepted until:

1. Every applicable test ID has a recorded PASS; remaining cases are explicitly BLOCKED with owner and reason, never silently omitted.
2. All P0/P1 safety cases pass, including no duplicate exposure, protective-stop verification, unknown-order reconciliation, and portfolio budget atomicity.
3. All supported venue/product combinations have adapter contract coverage; sandbox-specific semantics are verified for each venue/product pair intended for use.
4. Backtest methodology prevents look-ahead and reports out-of-sample and walk-forward evidence.
5. Paper campaign reaches 30 consecutive days and at least 100 closed positions, with fault/recovery evidence.
6. Coverage reports are reviewed by module and branch, not just one aggregate percentage. Coverage alone is not a substitute for assertions.
7. No unresolved critical/high safety defect remains.
8. Operator runbook, rollback, monitoring, and incident response are reviewed separately.

## Current known baseline (not a fresh test execution)

The repository's last inspected CI run reported 388 Python tests passed, Python total line coverage 74%, and the PostgreSQL concurrency script completed 10 iterations without errors. Go scanner CI was successful. These results apply only to that commit and those CI scenarios. They do not imply the matrix above has passed.

Known scope limits at the time this matrix was authored:
- The offline backtester replays already-validated signals; it does not generate strategy signals from raw candles.
- Automatic Futures SHORT child-hedge orchestration is deferred in v1.
- Exchange sandbox orders, venue-specific margin behavior, and long-duration paper trading have not been evidenced.
- This document defines required coverage; it does not mark unexecuted cases as passing.


### N. Enterprise Directional scanner hardening

| ID | Required scenario | Expected result |
|---|---|---|
| DGO-001 | Opportunity Pool schema missing, unknown, or incompatible | Go scanner rejects input; Python rejects unsupported snapshot schema |
| DGO-002 | Candidate schema/stage missing or Python-validation flag false | Python refuses candidate before strategy evaluation |
| DGO-003 | Go/Python EMA screening periods differ | Python rejects candidate with explicit config-mismatch reason |
| DGO-004 | Candidate generated in future, expired, or TTL beyond contract | Python rejects; Go configuration refuses TTL above 30 minutes |
| DGO-005 | Two or more Go scanner replicas claim the same candidate | Redis SET NX PX permits one durable candidate claim |
| DGO-006 | Pub/Sub notification fails after durable latest-candidate write | Candidate remains available through latest-key polling; notification failure is counted |
| DGO-007 | Oversized, null, malformed, or excessive Opportunity Pool | Scanner fails closed within bounded payload/count limits |
| DGO-008 | Duplicate, malformed, stale, future, or gapped OHLCV candles | Scanner rejects the affected opportunity with a stable reason code |
| DGO-009 | Redis ACL authentication succeeds/fails | Correct AUTH handshake; failure prevents scanning and does not leak credentials |
| DGO-010 | Redis TLS enabled with invalid certificate/server name | Connection fails closed; no insecure TLS bypass |
| DGO-011 | Redis unavailable or scan timeout occurs | Bounded exponential backoff, degraded health status, no fabricated candidate |
| DGO-012 | Candidate pool contains Hedge route-selected and not-selected markets | Hedge strategy disposition remains metadata; shared safety/data-quality gates still apply |
| DGO-013 | 60-market multi-venue pool under sustained refresh | Bounded concurrency, fair route coverage, measured latency and memory |
| DGO-014 | Redis restart, failover, or network partition | Stale pool/candidate expiry enforced; recovery and duplicate behavior verified |
| DGO-015 | Long-running scanner process | Soak test verifies bounded memory, goroutines, connections, and stable metrics |

DGO-001 through DGO-009 have unit/contract coverage added in the Directional branch; Redis-backed atomic claim and authenticated RESP behavior are covered by CI tests. TLS certificate failure, Redis HA/failover, DGO-013 load testing, and DGO-015 soak testing still require dedicated infrastructure evidence. Do not mark those blocked scenarios PASS based only on unit tests.


### N. Shared Hedge-scanner market-data contract

| ID | Required scenario | Expected result |
|---|---|---|
| SHARED-001 | Market discovery refresh cadence | Registry refreshes every 15 minutes; active/delisted markets are reflected |
| SHARED-002 | OHLCV producer cadence | 4H/1H/15M/5M snapshots refresh every 60 seconds |
| SHARED-003 | Hedge route orderbook freshness | Existing Hedge fast polling and 2.5-second freshness contract are unchanged |
| SHARED-004 | Additional Directional orderbooks | Same Hedge scanner adapters refresh Hedge-selected assets not already covered by Hedge streams every 10 seconds |
| SHARED-005 | Redis orderbook publication | Shared books publish every 5 seconds with 15-second TTL and timestamp checks |
| SHARED-006 | Spot execution eligibility | Go analysis may screen a Hedge-selected one-venue Spot asset; Python entry requires at least two active connected CEXs |
| SHARED-007 | Futures execution eligibility | Go analysis may screen a Hedge-selected one-venue linear USDT Futures asset; Python entry requires at least two active CEXs; Spot availability cannot satisfy Futures eligibility |
| SHARED-008 | Symbol/contract mapping | Raw market ID, canonical symbol, market type, quote/settlement, and contract properties must agree |
| SHARED-009 | Hedge-selected universe | Only bases in Hedge MatchResult.MatchedBaseAssets are published; Hedge profitability rejection does not remove them; all active venue/market-type records are included, even if one venue only |
| SHARED-010 | One venue has stale/missing orderbook or OHLCV | That venue is rejected; fewer than two execution-ready venues means no new entry |
| SHARED-011 | Different venue signal-candle timestamps | Do not combine venues with mismatched signal candles; no entry |
| SHARED-012 | Shared Redis schema, malformed JSON, wrong symbol/venue/type | Consumer rejects the snapshot and fails closed |
| SHARED-013 | Venue ranking | Compare fees, spread, estimated slippage, orderbook depth, and executable price from shared scanner snapshots |
| SHARED-014 | Live pre-order validation | Refresh the selected CEX's live 5M candles and orderbook; reject if freshness, chase, spread, slippage, or depth rules fail |
| SHARED-015 | Selected venue preflight/order failure | No automatic fallback to another CEX for the same signal attempt |
| SHARED-016 | Automatic Futures routing | At least two active linear USDT Futures venues, explicit per-venue balance params, and same signal-candle timestamp are required |
| SHARED-017 | Redis outage or expired TTL | Missing shared data blocks new entries; no direct market-data collector fallback is started |
| SHARED-018 | Container startup | Default Compose starts the shared Hedge scanner and analysis-only Directional scanner; Directional order entry remains disabled by default |
| SHARED-019 | Hedge selection becomes empty | Active Directional OHLCV pool is deleted immediately; stale selected assets are not reused until TTL |

The shared market-data source and base-asset selection authority is the
Hedge scanner. Directional consumes Redis snapshots only for bases in Hedge's
route-matcher MatchedBaseAssets set; this structural selection is independent
of profitability. Directional does not consume Hedge arbitrage signals or
strategy-specific profitability rejection outcomes. Live CCXT access remains
limited to the selected venue's final pre-order validation and account/order/
position/protection operations that require live exchange state.
