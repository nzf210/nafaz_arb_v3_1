package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"log"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	"nafaz_arb/internal/directional"
	"nafaz_arb/internal/sink"
)

const (
	maxPoolPayloadBytes = 8 << 20
	maxPoolOpportunities = 1000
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
	flag.Parse()
	if !*dryRun { log.Fatal("Directional scanner is analysis-only; order execution is not supported") }
	if strings.TrimSpace(*redisAddr) == "" || *poll <= 0 { log.Fatal("invalid Redis address or poll interval") }

	store := sink.NewRESPClient(*redisAddr, 3*time.Second)
	evaluator := directional.Evaluator{Config: directional.DefaultConfig()}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	log.Printf("Directional Go scanner started; pool=%s channel=%s dry_run=true", directional.OpportunityPoolKey, directional.CandidateChannel)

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
	if len(raw) > maxPoolPayloadBytes { return fmt.Errorf("opportunity pool exceeds %d-byte safety limit", maxPoolPayloadBytes) }
	var opportunities []directional.Opportunity
	if err := json.Unmarshal([]byte(raw), &opportunities); err != nil { return fmt.Errorf("decode opportunity pool: %w", err) }
	if opportunities == nil { return errors.New("opportunity pool must be a JSON array, not null") }
	if len(opportunities) > maxPoolOpportunities {
		return fmt.Errorf("opportunity pool has %d entries; limit is %d", len(opportunities), maxPoolOpportunities)
	}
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
