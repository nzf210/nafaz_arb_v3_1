# Directional v1 — Test Execution Evidence

**Report date:** 2026-12-04  
**Repository:** `nzf210/nafaz_arb_v3_1`  
**Branch:** `feat/directional-trading-v1`  
**Commit under test:** `d2b089557c9659e06c5f0f8233a0750ec6d72aef`  
**Workflow run:** [NAFAZ ARB CI #491](https://github.com/nzf210/nafaz_arb_v3_1/actions/runs/47364994579)

## 1. Verified automated CI results

| Suite | Result | Evidence |
|---|---|---|
| Python executor pytest | PASS — 388 passed in 5.29s | CI job `Python executor tests` |
| Python line + branch coverage | 74% aggregate | 7,418 statements; 1,665 missed; 2,930 branches; 726 partial |
| PostgreSQL real concurrency verification | PASS — 10 independent workers completed, 0 errors | PostgreSQL 16; exactly one row verified for the unique concurrency key |
| PostgreSQL migration rollback/retry test | PASS as part of pytest suite | Injected `SELECT 1 / 0` deliberately forces migration failure; test asserts rollback leaves no partial table, then reruns valid migration and verifies idempotency |
| Go scanner unit tests | PASS | `go test ./... -coverprofile=coverage.out` |
| Go package coverage | Recorded below | Per-package statement coverage |

### Go package coverage

| Package | Coverage |
|---|---:|
| `cmd/scanner` | 73.8% |
| `internal/adapter` | 76.1% |
| `internal/adapter/bybit` | 53.6% |
| `internal/adapter/mexc` | 48.0% |
| `internal/adapter/okx` | 60.0% |
| `internal/adapter/resilience` | 63.2% |
| `internal/domain` | 73.6% |
| `internal/engine` | 61.1% |
| `internal/sink` | 49.5% |

The PostgreSQL log contains a division-by-zero ERROR because the migration safety test intentionally appends `SELECT 1 / 0` to a disposable-schema migration to test transaction rollback. This is the expected injected failure, not a failure of the CI job. The pytest suite completed successfully.

## 2. What PASS means here

The above PASS statuses apply only to the automated tests actually executed in the cited CI run. They do not mean every row in `DIRECTIONAL_EXHAUSTIVE_TEST_PLAN.md` has been executed. Unit tests use fakes for exchange adapters and do not establish actual exchange sandbox behavior.

## 3. Not yet executed / blocked

| Area | Status | Why it is not marked PASS |
|---|---|---|
| Actual Spot best-CEX order selection across exchange sandbox accounts | BLOCKED | No exchange sandbox runtime/test credentials available to this execution session |
| Actual Futures SHORT order and exchange-side position verification | BLOCKED | No sandbox execution environment |
| Exchange-specific initial margin, leverage tiers, and collateral behavior | BLOCKED | Requires per-venue sandbox account and current market/product configuration |
| Actual protective stop placement, trigger, and exchange-side verification | BLOCKED | Requires sandbox order endpoint and supported test market |
| Partial fill, rejected order, ambiguous timeout, cancel race, disconnect | BLOCKED | Requires sandbox order lifecycle or controlled exchange simulator not available here |
| Restart recovery against actual exchange positions and stop orders | BLOCKED | Requires isolated runtime with PostgreSQL, Redis, and sandbox accounts |
| Multi-venue concurrency and portfolio cap under live sandbox load | BLOCKED | Requires isolated multi-venue runtime |
| Raw-candle to production-equivalent signal generation | NOT IMPLEMENTED / BLOCKED | Current backtester replays prevalidated signals; it does not generate signals from raw candles |
| Walk-forward and out-of-sample historical evaluation | NOT RUN | No approved, validated historical dataset and strategy replay pipeline supplied |
| Parameter sensitivity and regime robustness campaign | NOT RUN | Depends on valid historical signal generation and dataset |
| 30 consecutive days paper trading and 100 closed simulated positions | NOT RUN | Requires a continuously running paper-broker environment and evidence retention |
| Extended chaos, soak, and resource-exhaustion campaign | NOT RUN | Requires dedicated disposable long-running environment |

## 4. Coverage interpretation and release gate

- Python aggregate coverage is **74%**, not 95% line / 90% branch.
- Go package coverage ranges from **48.0% to 76.1%** in this run.
- Coverage is a measurement, not proof that assertions cover every risk invariant.
- The latest run does not establish all supported exchange/product combinations, exchange-specific stop semantics, margin tiers, or sandbox order behavior.
- Directional remains a draft PR and is not approved for production.
- No live order, real-money trade, VPS access, deployment, merge, or production modification was performed.

## 5. Next required execution environment

To move the BLOCKED items to PASS, a dedicated isolated runner must provide:
1. Disposable PostgreSQL and Redis instances.
2. Sandbox/testnet-only exchange accounts for every venue/product pair in scope.
3. Credentials injected only through a secure secret store/environment, never committed or pasted into chat.
4. Explicit proof that CCXT clients are in sandbox mode and use sandbox endpoints; no production fallback.
5. Test-only balances within the approved aggregate allocation cap.
6. Captured redacted order, fill, stop, position, and reconciliation evidence.

If any exchange does not offer a usable sandbox for the required product or conditional order type, record that test as BLOCKED or NOT APPLICABLE with the limitation; do not substitute a live-money test.
