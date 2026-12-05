package main

import (
	"sort"
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"log"
	"os"
	"os/signal"
	"strconv"
	"strings"
	"syscall"
	"time"

	"nafaz_arb/internal/directional"
	"nafaz_arb/internal/sink"
)

const (
	scannerHealthKey = "directional:scanner:health"
	scannerMetricsKey = "directional:scanner:metrics"
)

type atomicTTLStore interface {
	SetNXTTL(ctx context.Context, key, value string, ttl time.Duration) (bool, error)
}

func main() {
	redisAddr := flag.String("redis-addr", envOr("REDIS_ADDR", "127.0.0.1:6379"), "Redis address")
	poll := flag.Duration("poll", 2*time.Second, "Opportunity Pool polling interval")
	dryRun := flag.Bool("dry-run", true, "publish candidates only; never submit orders")
	emaFast := flag.Int("ema-fast", envInt("DIRECTIONAL_EMA_FAST_PERIOD", 20), "4H screening EMA fast period; must match Python")
	emaSlow := flag.Int("ema-slow", envInt("DIRECTIONAL_EMA_SLOW_PERIOD", 50), "4H screening EMA slow period; must match Python")
	structureLookback := flag.Int("structure-lookback", envInt("DIRECTIONAL_STRUCTURE_LOOKBACK", 20), "minimum 1H history lookback")
	volumeLookback := flag.Int("volume-lookback", envInt("DIRECTIONAL_VOLUME_LOOKBACK", 20), "minimum 15M history lookback")
	maxSnapshotStaleness := flag.Duration("max-snapshot-staleness", envDuration("DIRECTIONAL_MAX_SNAPSHOT_STALENESS", 90*time.Second), "maximum Redis snapshot age")
	maxCandleStaleness := flag.Duration("max-candle-staleness", envDuration("DIRECTIONAL_MAX_CANDLE_STALENESS", 0), "maximum candle age; zero uses two intervals")
	candidateTTL := flag.Duration("candidate-ttl", envDuration("DIRECTIONAL_CANDIDATE_TTL", 20*time.Minute), "candidate lifetime")
	maxCandleGap := flag.Float64("max-candle-gap-intervals", envFloat("DIRECTIONAL_MAX_CANDLE_GAP_INTERVALS", 2.0), "maximum adjacent candle timestamp gap in intervals")
	flag.Parse()
	if !*dryRun { log.Fatal("Directional scanner is analysis-only; order execution is not supported") }
	if strings.TrimSpace(*redisAddr) == "" || *poll <= 0 { log.Fatal("invalid Redis address or poll interval") }

	cfg := directional.DefaultConfig()
	cfg.EMAFastPeriod, cfg.EMASlowPeriod = *emaFast, *emaSlow
	cfg.StructureLookback, cfg.VolumeLookback = *structureLookback, *volumeLookback
	cfg.MaxSnapshotStaleness, cfg.MaxCandleStaleness = *maxSnapshotStaleness, *maxCandleStaleness
	cfg.CandidateTTL, cfg.MaxCandleGapIntervals = *candidateTTL, *maxCandleGap
	if err := cfg.Validate(); err != nil { log.Fatalf("invalid Directional scanner configuration: %v", err) }
	evaluator := directional.Evaluator{Config: cfg}
	redisUsername := strings.TrimSpace(os.Getenv("REDIS_USERNAME"))
	redisPassword := os.Getenv("REDIS_PASSWORD")
	if redisUsername != "" && redisPassword == "" { log.Fatal("REDIS_USERNAME requires REDIS_PASSWORD") }
	redisTLS := envBool("REDIS_TLS", false)
	store := sink.NewRESPClientWithOptions(sink.RESPClientOptions{
		Addr: *redisAddr, Timeout: 3*time.Second,
		Username: redisUsername, Password: redisPassword,
		TLSEnabled: redisTLS, ServerName: strings.TrimSpace(os.Getenv("REDIS_TLS_SERVER_NAME")),
	})
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	log.Printf("Directional Go scanner started; pool=%s channel=%s dry_run=true redis_tls=%t redis_auth=%t ema_fast=%d ema_slow=%d", directional.OpportunityPoolKey, directional.CandidateChannel, redisTLS, redisPassword != "", cfg.EMAFastPeriod, cfg.EMASlowPeriod)

	backoff := time.Second
	for {
		scanCtx, cancel := context.WithTimeout(ctx, 10*time.Second)
		err := scanOnce(scanCtx, store, evaluator, time.Now())
		if err != nil {
			log.Printf("directional scan failed closed: %v", err)
			_ = recordHealth(ctx, store, "degraded", err)
		} else {
			backoff = time.Second
			_ = recordHealth(ctx, store, "healthy", nil)
		}
		cancel()
		wait := *poll
		if err != nil && backoff > wait { wait = backoff }
		if err != nil { backoff *= 2; if backoff > 30*time.Second { backoff = 30*time.Second } }
		timer := time.NewTimer(wait)
		select {
		case <-ctx.Done():
			timer.Stop()
			return
		case <-timer.C:
		}
	}
}

func scanOnce(ctx context.Context, store sink.KVStore, evaluator directional.Evaluator, now time.Time) error {
	atomicStore, ok := store.(atomicTTLStore)
	if !ok { return errors.New("Redis store does not support atomic SET NX with TTL") }
	raw, err := store.Get(ctx, directional.OpportunityPoolKey)
	if err != nil {
		if errors.Is(err, sink.ErrKeyNotFound) { return recordScanMetric(ctx, store, "empty_pools", 1) }
		return err
	}
	if len(raw) > directional.MaxOpportunityPoolBytes { return fmt.Errorf("opportunity pool exceeds %d-byte safety limit", directional.MaxOpportunityPoolBytes) }
	var snapshot directional.UniverseSnapshot
	if err := json.Unmarshal([]byte(raw), &snapshot); err != nil { return fmt.Errorf("decode Hedge universe snapshot: %w", err) }
	opportunities, err := flattenUniverseSnapshot(snapshot, now, evaluator.Config.MaxSnapshotStaleness)
	if err != nil { return err }
	if err := recordScanMetric(ctx, store, "scan_cycles", 1); err != nil { return err }
	if err := recordScanMetric(ctx, store, "opportunities_seen", int64(len(opportunities))); err != nil { return err }

	for _, op := range opportunities {
		if err := ctx.Err(); err != nil { return err }
		candidate, reason := evaluator.Evaluate(op, now)
		if candidate == nil {
			_ = recordScanMetric(ctx, store, "rejected:"+safeMetricField(reason), 1)
			continue
		}
		payload, err := json.Marshal(candidate)
		if err != nil { return fmt.Errorf("encode candidate %s: %w", candidate.CandidateID, err) }
		ttl := time.Duration(candidate.ExpiresAtMs-now.UnixMilli()) * time.Millisecond
		if ttl <= 0 { continue }
		key := directional.CandidateKeyPrefix + candidate.CandidateID
		created, err := atomicStore.SetNXTTL(ctx, key, string(payload), ttl)
		if err != nil { return fmt.Errorf("claim candidate idempotency key: %w", err) }
		if !created {
			_ = recordScanMetric(ctx, store, "candidate_duplicates", 1)
			continue
		}
		latestKey := "directional:candidate:latest:" + candidate.Exchange + ":" + candidate.Symbol
		if err := store.SetTTL(ctx, latestKey, string(payload), ttl); err != nil {
			_ = store.Del(ctx, key)
			return fmt.Errorf("write latest candidate: %w", err)
		}
		// The latest-candidate key is the durable consumer contract. Pub/Sub is
		// only a low-latency hint, so a transient publish failure must not erase it.
		if err := store.Publish(ctx, directional.CandidateChannel, string(payload)); err != nil {
			_ = recordScanMetric(ctx, store, "pubsub_publish_failures", 1)
			log.Printf("candidate stored but Pub/Sub notification failed candidate=%s err=%v", candidate.CandidateID, err)
		} else {
			_ = recordScanMetric(ctx, store, "pubsub_notifications", 1)
		}
		_ = recordScanMetric(ctx, store, "candidates_written", 1)
	}
	return nil
}

func flattenUniverseSnapshot(snapshot directional.UniverseSnapshot, now time.Time, maxAge time.Duration) ([]directional.Opportunity, error) {
	if snapshot.SchemaVersion != directional.UniverseSchemaVersion {
		return nil, fmt.Errorf("unsupported Hedge universe schema %q", snapshot.SchemaVersion)
	}
	if snapshot.Status != "ready" || snapshot.Version <= 0 || snapshot.GeneratedAtMs <= 0 {
		return nil, errors.New("Hedge universe snapshot is not ready or has invalid version metadata")
	}
	generatedAt := time.UnixMilli(snapshot.GeneratedAtMs)
	if generatedAt.After(now.Add(5 * time.Second)) {
		return nil, errors.New("Hedge universe snapshot is future-dated")
	}
	if maxAge > 0 && now.Sub(generatedAt) > maxAge {
		return nil, fmt.Errorf("Hedge universe snapshot is stale: age=%s limit=%s", now.Sub(generatedAt), maxAge)
	}
	if snapshot.Assets == nil {
		return nil, errors.New("Hedge universe snapshot assets must be an object")
	}
	if snapshot.MarketCount < 0 || snapshot.MarketCount > directional.MaxOpportunityPoolEntries {
		return nil, fmt.Errorf("Hedge universe market count %d exceeds safety limit", snapshot.MarketCount)
	}
	opportunities := make([]directional.Opportunity, 0, snapshot.MarketCount)
	for base, markets := range snapshot.Assets {
		if strings.TrimSpace(base) == "" || markets == nil {
			return nil, errors.New("Hedge universe contains an empty asset or null market list")
		}
		for _, market := range markets {
			if market.SchemaVersion != directional.SchemaVersion {
				return nil, fmt.Errorf("asset %s contains unsupported market schema %q", base, market.SchemaVersion)
			}
			symbolBase := strings.SplitN(market.Symbol, "/", 2)[0]
			if !strings.EqualFold(symbolBase, base) {
				return nil, fmt.Errorf("market %s is stored under mismatched asset %s", market.Symbol, base)
			}
			opportunities = append(opportunities, market)
		}
	}
	if len(opportunities) != snapshot.MarketCount {
		return nil, fmt.Errorf("Hedge universe market count mismatch: metadata=%d actual=%d", snapshot.MarketCount, len(opportunities))
	}
	if len(opportunities) > directional.MaxOpportunityPoolEntries {
		return nil, fmt.Errorf("Hedge universe has %d markets; limit is %d", len(opportunities), directional.MaxOpportunityPoolEntries)
	}
	sort.Slice(opportunities, func(i, j int) bool {
		if opportunities[i].Exchange != opportunities[j].Exchange { return opportunities[i].Exchange < opportunities[j].Exchange }
		if opportunities[i].Symbol != opportunities[j].Symbol { return opportunities[i].Symbol < opportunities[j].Symbol }
		return opportunities[i].MarketType < opportunities[j].MarketType
	})
	return opportunities, nil
}

func recordScanMetric(ctx context.Context, store sink.KVStore, field string, delta int64) error {
	_, err := store.HIncrBy(ctx, scannerMetricsKey, field, delta)
	return err
}

func recordHealth(ctx context.Context, store sink.KVStore, status string, scanErr error) error {
	message := ""
	if scanErr != nil { message = scanErr.Error() }
	payload, err := json.Marshal(map[string]any{
		"status": status, "updated_at_ms": time.Now().UnixMilli(),
		"last_error": message, "dry_run": true,
	})
	if err != nil { return err }
	return store.SetTTL(ctx, scannerHealthKey, string(payload), 30*time.Second)
}

func safeMetricField(value string) string {
	value = strings.ToLower(strings.TrimSpace(value))
	value = strings.ReplaceAll(value, " ", "_")
	if len(value) > 96 { value = value[:96] }
	if value == "" { return "unknown" }
	return value
}

func envOr(key, fallback string) string {
	if value := strings.TrimSpace(os.Getenv(key)); value != "" { return value }
	return fallback
}

func envInt(key string, fallback int) int {
	value := strings.TrimSpace(os.Getenv(key))
	if value == "" { return fallback }
	parsed, err := strconv.Atoi(value)
	if err != nil { log.Fatalf("invalid %s: %v", key, err) }
	return parsed
}

func envFloat(key string, fallback float64) float64 {
	value := strings.TrimSpace(os.Getenv(key))
	if value == "" { return fallback }
	parsed, err := strconv.ParseFloat(value, 64)
	if err != nil { log.Fatalf("invalid %s: %v", key, err) }
	return parsed
}

func envBool(key string, fallback bool) bool {
	value := strings.TrimSpace(os.Getenv(key))
	if value == "" { return fallback }
	parsed, err := strconv.ParseBool(value)
	if err != nil { log.Fatalf("invalid %s: %v", key, err) }
	return parsed
}

func envDuration(key string, fallback time.Duration) time.Duration {
	value := strings.TrimSpace(os.Getenv(key))
	if value == "" { return fallback }
	parsed, err := time.ParseDuration(value)
	if err != nil { log.Fatalf("invalid %s: %v", key, err) }
	return parsed
}
