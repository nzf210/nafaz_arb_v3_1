package directional

import (
	"errors"
	"fmt"
	"math"
	"sort"
	"strings"
	"time"
)

// Evaluator performs a conservative market-screening pass. Python remains the
// authoritative strategy validator for ADX, confirmed swings, stops and targets.
type Evaluator struct { Config Config }

func (cfg Config) Validate() error {
	if cfg.EMAFastPeriod < 2 || cfg.EMASlowPeriod <= cfg.EMAFastPeriod ||
		cfg.StructureLookback < 2 || cfg.VolumeLookback < 2 ||
		!finitePositive(cfg.MinimumVolumeRatio) ||
		cfg.MaxSnapshotStaleness <= 0 || cfg.CandidateTTL <= 0 ||
		cfg.MaxCandleStaleness < 0 ||
		!finitePositive(cfg.MaxCandleGapIntervals) || cfg.MaxCandleGapIntervals < 1 {
		return errors.New("invalid directional scanner configuration")
	}
	return nil
}

func (e Evaluator) Evaluate(op Opportunity, now time.Time) (*Candidate, string) {
	cfg := e.Config
	if cfg.Validate() != nil { return nil, "invalid_directional_scanner_config" }
	if op.SchemaVersion != SchemaVersion { return nil, "opportunity_schema_version_unsupported" }
	if now.IsZero() || strings.TrimSpace(op.OpportunityID) == "" ||
		strings.TrimSpace(op.Exchange) == "" || strings.TrimSpace(op.Symbol) == "" {
		return nil, "invalid_opportunity_identity_or_clock"
	}
	if op.MarketData.SnapshotTimestampMs <= 0 {
		return nil, "market_snapshot_timestamp_missing"
	}
	nowMs := now.UnixMilli()
	snapshotAge := nowMs - op.MarketData.SnapshotTimestampMs
	if snapshotAge < -1000 || time.Duration(snapshotAge)*time.Millisecond > cfg.MaxSnapshotStaleness {
		return nil, "market_snapshot_stale_or_future"
	}
	stalenessFor := func(interval time.Duration) time.Duration {
		if cfg.MaxCandleStaleness > 0 { return cfg.MaxCandleStaleness }
		return 2 * interval
	}
	c4h, reason := closedCandles(op.MarketData.Candles["4h"], cfg.EMASlowPeriod, 4*time.Hour, now, stalenessFor(4*time.Hour), cfg.MaxCandleGapIntervals)
	if reason != "" { return nil, "4h_" + reason }
	_, reason = closedCandles(op.MarketData.Candles["1h"], cfg.StructureLookback+1, time.Hour, now, stalenessFor(time.Hour), cfg.MaxCandleGapIntervals)
	if reason != "" { return nil, "1h_" + reason }
	c15m, reason := closedCandles(op.MarketData.Candles["15m"], cfg.VolumeLookback+1, 15*time.Minute, now, stalenessFor(15*time.Minute), cfg.MaxCandleGapIntervals)
	if reason != "" { return nil, "15m_" + reason }
	c5m, reason := closedCandles(op.MarketData.Candles["5m"], 2, 5*time.Minute, now, stalenessFor(5*time.Minute), cfg.MaxCandleGapIntervals)
	if reason != "" { return nil, "5m_" + reason }

	fast := ema(closes(c4h), cfg.EMAFastPeriod)
	slow := ema(closes(c4h), cfg.EMASlowPeriod)
	if !finitePositive(fast) || !finitePositive(slow) { return nil, "4h_indicator_warmup_incomplete" }

	action, regime := "", ""
	if fast > slow { action, regime = "SPOT_LONG", "bullish_bias" } else if fast < slow { action, regime = "FUTURES_SHORT", "bearish_bias" } else { return nil, "4h_regime_sideways" }
	marketType := strings.ToLower(strings.TrimSpace(op.MarketType))
	if action == "SPOT_LONG" && marketType != "spot" { return nil, "spot_long_requires_spot_market" }
	if action == "FUTURES_SHORT" && marketType != "linear_perp" && marketType != "linear_perpetual" {
		return nil, "futures_short_requires_linear_perpetual_market"
	}
	latest5m := c5m[len(c5m)-1]
	latest15m := c15m[len(c15m)-1]
	if !finitePositive(latest5m.Close) || latest15m.TimestampMs <= 0 { return nil, "execution_reference_invalid" }

	candidateID := fmt.Sprintf("%s:%s:%s:%s:%d", SchemaVersion, op.Exchange, op.Symbol, action, latest15m.TimestampMs)
	return &Candidate{
		SchemaVersion: SchemaVersion, Stage: "market_screen",
		RequiresPythonValidation: true,
		ScreeningEMAFastPeriod: cfg.EMAFastPeriod, ScreeningEMASlowPeriod: cfg.EMASlowPeriod,
		CandidateID: candidateID, OpportunityID: op.OpportunityID,
		Exchange: op.Exchange, Symbol: op.Symbol, MarketType: op.MarketType,
		Action: action, Regime: regime,
		Reason: "4h_directional_bias_data_quality_passed_python_strategy_validation_required",
		ReferencePrice: latest5m.Close, SignalTimestampMs: latest15m.TimestampMs,
		GeneratedAtMs: nowMs, ExpiresAtMs: now.Add(cfg.CandidateTTL).UnixMilli(),
		HedgeStatus: op.HedgeStatus, HedgeReason: op.HedgeReason,
	}, ""
}

func closedCandles(input []Candle, required int, interval time.Duration, now time.Time, maxStale time.Duration, maxGapIntervals float64) ([]Candle, string) {
	if required < 1 || interval <= 0 || !finitePositive(maxGapIntervals) { return nil, "invalid_candle_validation_config" }
	candles := make([]Candle, 0, len(input))
	for _, c := range input {
		if !c.Closed { continue }
		if c.TimestampMs <= 0 || !finitePositive(c.Open) || !finitePositive(c.High) ||
			!finitePositive(c.Low) || !finitePositive(c.Close) ||
			!finiteNonNegative(c.Volume) ||
			c.High < math.Max(c.Open, c.Close) || c.Low > math.Min(c.Open, c.Close) || c.High < c.Low {
			return nil, "candle_invalid"
		}
		candles = append(candles, c)
	}
	sort.Slice(candles, func(i,j int) bool { return candles[i].TimestampMs < candles[j].TimestampMs })
	if len(candles) < required { return nil, "candle_history_insufficient" }
	maxGapMs := int64(float64(interval.Milliseconds()) * maxGapIntervals)
	for i := 1; i < len(candles); i++ {
		delta := candles[i].TimestampMs - candles[i-1].TimestampMs
		if delta <= 0 { return nil, "candle_timestamps_not_increasing" }
		if delta > maxGapMs { return nil, "candle_history_gap_detected" }
	}
	last := candles[len(candles)-1]
	age := now.UnixMilli() - (last.TimestampMs + interval.Milliseconds())
	if age < -1000 || (maxStale > 0 && time.Duration(age)*time.Millisecond > maxStale) {
		return nil, "candle_stale_or_future"
	}
	return candles, ""
}

// ema uses the same SMA seed and recursive update as directional_indicators.py.
func ema(values []float64, period int) float64 {
	if period < 1 || len(values) < period { return 0 }
	seed := 0.0
	for _, v := range values[:period] {
		if !finitePositive(v) { return 0 }
		seed += v
	}
	value := seed / float64(period)
	alpha := 2.0 / float64(period+1)
	for _, v := range values[period:] {
		if !finitePositive(v) { return 0 }
		value = (v-value)*alpha + value
	}
	return value
}
func closes(c []Candle) []float64 { out:=make([]float64,len(c)); for i,v:=range c { out[i]=v.Close }; return out }
func finitePositive(v float64) bool { return !math.IsNaN(v) && !math.IsInf(v,0) && v>0 }
func finiteNonNegative(v float64) bool { return !math.IsNaN(v) && !math.IsInf(v,0) && v>=0 }

var ErrInvalidOpportunity = errors.New("invalid directional opportunity")
