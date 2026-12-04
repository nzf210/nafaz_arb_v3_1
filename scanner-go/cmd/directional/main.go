package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"log"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	"nafaz_arb/internal/directional"
	"nafaz_arb/internal/sink"
)

func main() {
	redisAddr := flag.String("redis-addr", envOr("REDIS_ADDR", "127.0.0.1:6379"), "Redis address")
	poll := flag.Duration("poll", 2*time.Second, "Opportunity Pool polling interval")
	dryRun := flag.Bool("dry-run", true, "publish candidates only; never submit orders")
	flag.Parse()
	if !*dryRun {
		log.Fatal("Directional scanner is analysis-only; order execution is not supported")
	}
	if strings.TrimSpace(*redisAddr) == "" || *poll <= 0 {
		log.Fatal("invalid Redis address or poll interval")
	}

	store := sink.NewRESPClient(*redisAddr, 3*time.Second)
	evaluator := directional.Evaluator{Config: directional.DefaultConfig()}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	log.Printf("Directional Go scanner started; pool=%s channel=%s dry_run=true", directional.OpportunityPoolKey, directional.CandidateChannel)

	ticker := time.NewTicker(*poll)
	defer ticker.Stop()
	for {
		if err := scanOnce(ctx, store, evaluator, time.Now()); err != nil {
			log.Printf("directional scan failed closed: %v", err)
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

func scanOnce(ctx context.Context, store *sink.RESPClient, evaluator directional.Evaluator, now time.Time) error {
	raw, err := store.Get(ctx, directional.OpportunityPoolKey)
	if err != nil {
		if errors.Is(err, sink.ErrKeyNotFound) {
			return nil
		}
		return err
	}
	var opportunities []directional.Opportunity
	if err := json.Unmarshal([]byte(raw), &opportunities); err != nil {
		return err
	}
	for _, op := range opportunities {
		candidate, reason := evaluator.Evaluate(op, now)
		if candidate == nil {
			log.Printf("candidate rejected opportunity=%s reason=%s", op.OpportunityID, reason)
			continue
		}
		payload, err := json.Marshal(candidate)
		if err != nil {
			return err
		}
		key := directional.CandidateKeyPrefix + candidate.CandidateID
		if _, err := store.Get(ctx, key); err == nil {
			continue
		} else if !errors.Is(err, sink.ErrKeyNotFound) {
			return err
		}
		ttl := time.Duration(candidate.ExpiresAtMs-now.UnixMilli()) * time.Millisecond
		if ttl <= 0 {
			continue
		}
		if err := store.SetTTL(ctx, key, string(payload), ttl); err != nil {
			return err
		}
		latestKey := "directional:candidate:latest:" + candidate.Exchange + ":" + candidate.Symbol
		if err := store.SetTTL(ctx, latestKey, string(payload), ttl); err != nil {
			_ = store.Del(ctx, key)
			return err
		}
		if err := store.Publish(ctx, directional.CandidateChannel, string(payload)); err != nil {
			_ = store.Del(ctx, key)
			return err
		}
	}
	return nil
}

func envOr(key, fallback string) string {
	if value := strings.TrimSpace(os.Getenv(key)); value != "" {
		return value
	}
	return fallback
}
