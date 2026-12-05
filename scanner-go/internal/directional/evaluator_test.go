package directional

import (
	"testing"
	"time"
)

func series(start int64, count int, interval time.Duration, base, step float64) []Candle {
	out := make([]Candle, count)
	for i := range out {
		close := base + float64(i)*step
		out[i] = Candle{
			TimestampMs: start + int64(i)*interval.Milliseconds(),
			Open: close - step/2, High: close + step, Low: close - step,
			Close: close, Volume: 100, Closed: true,
		}
	}
	return out
}

func validOpportunity(now time.Time) Opportunity {
	return Opportunity{
		SchemaVersion: SchemaVersion,
		OpportunityID: "opp-1", Exchange: "okx", Symbol: "BTC/USDT", MarketType: "spot",
		HedgeStatus: "rejected", HedgeReason: "spread_below_minimum",
		MarketData: MarketData{
			SnapshotTimestampMs: now.UnixMilli(),
			Candles: map[string][]Candle{
				"4h": series(now.Add(-81*4*time.Hour).UnixMilli(), 80, 4*time.Hour, 100, 1),
				"1h": series(now.Add(-31*time.Hour).UnixMilli(), 30, time.Hour, 100, 1),
				"15m": series(now.Add(-10*time.Hour-15*time.Minute).UnixMilli(), 40, 15*time.Minute, 100, 1),
				"5m": series(now.Add(-25*time.Minute).UnixMilli(), 4, 5*time.Minute, 130, 0.1),
			},
		},
	}
}

func TestEvaluateAllowsHedgeRejectedOpportunity(t *testing.T) {
	now := time.UnixMilli(1_800_000_000_000)
	op := validOpportunity(now)
	last1h := &op.MarketData.Candles["1h"][len(op.MarketData.Candles["1h"])-1]
	last1h.Close += 5
	last1h.High += 5
	last15m := &op.MarketData.Candles["15m"][len(op.MarketData.Candles["15m"])-1]
	last15m.Close += 5
	last15m.High += 5
	last15m.Volume = 150

	got, reason := (Evaluator{Config: DefaultConfig()}).Evaluate(op, now)
	if reason != "" {
		t.Fatalf("unexpected rejection: %s", reason)
	}
	if got == nil || got.Action != "SPOT_LONG" {
		t.Fatalf("expected Spot LONG candidate, got %#v", got)
	}
	if got.HedgeStatus != "rejected" || got.HedgeReason != "spread_below_minimum" {
		t.Fatalf("hedge disposition must be retained as metadata: %#v", got)
	}
}

func TestEvaluateRejectsStaleSnapshot(t *testing.T) {
	now := time.UnixMilli(1_800_000_000_000)
	op := validOpportunity(now)
	op.MarketData.SnapshotTimestampMs = now.Add(-2 * time.Minute).UnixMilli()
	if got, reason := (Evaluator{Config: DefaultConfig()}).Evaluate(op, now); got != nil || reason != "market_snapshot_stale_or_future" {
		t.Fatalf("expected stale snapshot rejection, got=%#v reason=%s", got, reason)
	}
}

func TestEvaluateRejectsMissingClosedCandles(t *testing.T) {
	now := time.UnixMilli(1_800_000_000_000)
	op := validOpportunity(now)
	last1h := &op.MarketData.Candles["1h"][len(op.MarketData.Candles["1h"])-1]
	last1h.Close += 5
	last1h.High += 5
	op.MarketData.Candles["15m"] = nil
	if got, reason := (Evaluator{Config: DefaultConfig()}).Evaluate(op, now); got != nil || reason != "15m_candle_history_insufficient" {
		t.Fatalf("expected missing 15m history rejection, got=%#v reason=%s", got, reason)
	}
}

func TestEvaluateIsScreeningOnlyAndDoesNotDuplicatePythonEntryRules(t *testing.T) {
	now := time.UnixMilli(1_800_000_000_000)
	op := validOpportunity(now)
	// Deliberately remove the old Go-only breakout and volume triggers. A valid
	// Python strategy setup must not be lost due to a stricter duplicate screen.
	last15m := &op.MarketData.Candles["15m"][len(op.MarketData.Candles["15m"])-1]
	last15m.Volume = 1
	got, reason := (Evaluator{Config: DefaultConfig()}).Evaluate(op, now)
	if reason != "" || got == nil { t.Fatalf("expected coarse market candidate, got=%#v reason=%s", got, reason) }
	if got.Stage != "market_screen" || !got.RequiresPythonValidation {
		t.Fatalf("candidate must be marked as screening-only: %#v", got)
	}
}

func TestEvaluateRejectsLargeCandleGap(t *testing.T) {
	now := time.UnixMilli(1_800_000_000_000)
	op := validOpportunity(now)
	candles := op.MarketData.Candles["1h"]
	// Remove three contiguous candles to simulate an exchange data outage.
	candles = append(candles[:10], candles[13:]...)
	op.MarketData.Candles["1h"] = candles
	if got, reason := (Evaluator{Config: DefaultConfig()}).Evaluate(op, now); got != nil || reason != "1h_candle_history_gap_detected" {
		t.Fatalf("expected gap rejection, got=%#v reason=%s", got, reason)
	}
}

func TestEMAUsesSMASeedLikePython(t *testing.T) {
	if got := ema([]float64{1, 2, 3, 4}, 3); got != 3 {
		t.Fatalf("expected SMA-seeded EMA 3, got %v", got)
	}
}

func TestConfigRejectsCandidateTTLOutsidePythonContract(t *testing.T) {
	cfg := DefaultConfig()
	cfg.CandidateTTL = 31 * time.Minute
	if err := cfg.Validate(); err == nil {
		t.Fatal("candidate TTL above the Python consumer contract must be rejected")
	}
}
