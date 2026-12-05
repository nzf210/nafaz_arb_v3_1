package main

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
	"time"

	"nafaz_arb/internal/directional"
	"nafaz_arb/internal/sink"
)

func candleSeries(start int64, count int, interval time.Duration, base, step float64) []directional.Candle {
	out := make([]directional.Candle, count)
	for i := range out {
		close := base + float64(i)*step
		out[i] = directional.Candle{
			TimestampMs: start + int64(i)*interval.Milliseconds(),
			Open: close-step/2, High: close+step, Low: close-step,
			Close: close, Volume: 100, Closed: true,
		}
	}
	return out
}

func poolFixture(now time.Time) directional.Opportunity {
	return directional.Opportunity{
		SchemaVersion: directional.SchemaVersion,
		OpportunityID: "opp-enterprise-1", Exchange: "okx", Symbol: "BTC/USDT",
		MarketType: "spot", HedgeStatus: "rejected", HedgeReason: "spread_below_minimum",
		MarketData: directional.MarketData{
			SnapshotTimestampMs: now.UnixMilli(),
			Candles: map[string][]directional.Candle{
				"4h": candleSeries(now.Add(-81*4*time.Hour).UnixMilli(), 80, 4*time.Hour, 100, 1),
				"1h": candleSeries(now.Add(-31*time.Hour).UnixMilli(), 30, time.Hour, 100, 1),
				"15m": candleSeries(now.Add(-10*time.Hour-15*time.Minute).UnixMilli(), 40, 15*time.Minute, 100, 1),
				"5m": candleSeries(now.Add(-25*time.Minute).UnixMilli(), 4, 5*time.Minute, 130, .1),
			},
		},
	}
}

func TestScanOncePersistsCandidateAndIsIdempotent(t *testing.T) {
	ctx := context.Background()
	store := sink.NewMemoryKVStore()
	now := time.UnixMilli(1_800_000_000_000)
	op := poolFixture(now)
	snapshot := directional.UniverseSnapshot{
		SchemaVersion: directional.UniverseSchemaVersion,
		Version: now.UnixMilli(), GeneratedAtMs: now.UnixMilli(),
		Status: "ready", MarketCount: 1,
		Assets: map[string][]directional.Opportunity{"BTC": {op}},
	}
	payload, err := json.Marshal(snapshot)
	if err != nil { t.Fatal(err) }
	if err := store.SetTTL(ctx, directional.OpportunityPoolKey, string(payload), time.Minute); err != nil { t.Fatal(err) }
	evaluator := directional.Evaluator{Config: directional.DefaultConfig()}

	if err := scanOnce(ctx, store, evaluator, now); err != nil { t.Fatalf("first scan: %v", err) }
	latestKey := "directional:candidate:latest:okx:BTC/USDT"
	raw, err := store.Get(ctx, latestKey)
	if err != nil { t.Fatalf("latest candidate missing: %v", err) }
	var candidate directional.Candidate
	if err := json.Unmarshal([]byte(raw), &candidate); err != nil { t.Fatal(err) }
	if candidate.Stage != "market_screen" || !candidate.RequiresPythonValidation {
		t.Fatalf("candidate is not marked for downstream Python validation: %+v", candidate)
	}
	if candidate.HedgeStatus != "rejected" || candidate.HedgeReason != "spread_below_minimum" {
		t.Fatalf("Hedge disposition metadata lost: %+v", candidate)
	}
	if got := len(store.PublishedMessages(directional.CandidateChannel)); got != 1 {
		t.Fatalf("expected one Pub/Sub notification, got %d", got)
	}

	if err := scanOnce(ctx, store, evaluator, now); err != nil { t.Fatalf("second scan: %v", err) }
	if got := len(store.PublishedMessages(directional.CandidateChannel)); got != 1 {
		t.Fatalf("duplicate scan must not republish candidate; messages=%d", got)
	}
	metrics := store.GetHash(scannerMetricsKey)
	if metrics["candidate_duplicates"] != "1" { t.Fatalf("duplicate metric missing: %v", metrics) }
}

func TestFlattenUniverseSnapshotRejectsMismatchedAssetGrouping(t *testing.T) {
	now := time.UnixMilli(1_800_000_000_000)
	op := poolFixture(now)
	snapshot := directional.UniverseSnapshot{
		SchemaVersion: directional.UniverseSchemaVersion,
		Version: now.UnixMilli(), GeneratedAtMs: now.UnixMilli(),
		Status: "ready", MarketCount: 1,
		Assets: map[string][]directional.Opportunity{"ETH": {op}},
	}
	if _, err := flattenUniverseSnapshot(snapshot, now, time.Minute); err == nil || !strings.Contains(err.Error(), "mismatched asset") {
		t.Fatalf("expected mismatched asset group to fail closed, got %v", err)
	}
}

func TestScanOnceRejectsMalformedAndOversizedPool(t *testing.T) {
	ctx := context.Background()
	store := sink.NewMemoryKVStore()
	now := time.UnixMilli(1_800_000_000_000)
	evaluator := directional.Evaluator{Config: directional.DefaultConfig()}

	if err := store.SetTTL(ctx, directional.OpportunityPoolKey, "{bad-json", time.Minute); err != nil { t.Fatal(err) }
	if err := scanOnce(ctx, store, evaluator, now); err == nil || !strings.Contains(err.Error(), "decode Hedge universe snapshot") {
		t.Fatalf("expected malformed payload rejection, got %v", err)
	}
	if err := store.SetTTL(ctx, directional.OpportunityPoolKey, strings.Repeat("x", directional.MaxOpportunityPoolBytes+1), time.Minute); err != nil { t.Fatal(err) }
	if err := scanOnce(ctx, store, evaluator, now); err == nil || !strings.Contains(err.Error(), "safety limit") {
		t.Fatalf("expected oversized payload rejection, got %v", err)
	}
}

func TestScanOnceRequiresAtomicStore(t *testing.T) {
	ctx := context.Background()
	store := sink.NewMemoryKVStore()
	// A wrapper intentionally hides SetNXTTL to prove that unsupported stores fail closed.
	wrapped := kvWithoutAtomic{KVStore: store}
	if err := scanOnce(ctx, wrapped, directional.Evaluator{Config: directional.DefaultConfig()}, time.Now()); err == nil {
		t.Fatal("expected scanner to reject a store without atomic deduplication")
	}
}

type kvWithoutAtomic struct { sink.KVStore }
