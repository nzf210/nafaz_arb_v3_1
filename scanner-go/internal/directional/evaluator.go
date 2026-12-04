package directional

import (
	"errors"
	"fmt"
	"math"
	"sort"
	"strings"
	"time"
)

type Evaluator struct { Config Config }

func (e Evaluator) Evaluate(op Opportunity, now time.Time) (*Candidate, string) {
	cfg := e.Config
	if cfg.EMAFastPeriod < 2 || cfg.EMASlowPeriod <= cfg.EMAFastPeriod ||
		cfg.StructureLookback < 2 || cfg.VolumeLookback < 2 ||
		!finitePositive(cfg.MinimumVolumeRatio) {
		return nil, "invalid_directional_scanner_config"
	}
	if strings.TrimSpace(op.OpportunityID) == "" || strings.TrimSpace(op.Exchange) == "" ||
		strings.TrimSpace(op.Symbol) == "" {
		return nil, "invalid_opportunity_identity"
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
	c4h, reason := closedCandles(op.MarketData.Candles["4h"], cfg.EMASlowPeriod, 4*time.Hour, now, stalenessFor(4*time.Hour))
	if reason != "" { return nil, "4h_" + reason }
	c1h, reason := closedCandles(op.MarketData.Candles["1h"], cfg.StructureLookback+1, time.Hour, now, stalenessFor(time.Hour))
	if reason != "" { return nil, "1h_" + reason }
	c15m, reason := closedCandles(op.MarketData.Candles["15m"], cfg.VolumeLookback+1, 15*time.Minute, now, stalenessFor(15*time.Minute))
	if reason != "" { return nil, "15m_" + reason }
	c5m, reason := closedCandles(op.MarketData.Candles["5m"], 2, 5*time.Minute, now, stalenessFor(5*time.Minute))
	if reason != "" { return nil, "5m_" + reason }

	fast := ema(closes(c4h), cfg.EMAFastPeriod)
	slow := ema(closes(c4h), cfg.EMASlowPeriod)
	if !finitePositive(fast) || !finitePositive(slow) { return nil, "4h_indicator_warmup_incomplete" }

	action, regime := "", ""
	if fast > slow { action, regime = "SPOT_LONG", "bullish" } else if fast < slow { action, regime = "FUTURES_SHORT", "bearish" } else { return nil, "4h_regime_sideways" }
	marketType := strings.ToLower(strings.TrimSpace(op.MarketType))
	if action == "SPOT_LONG" && marketType != "spot" { return nil, "spot_long_requires_spot_market" }
	if action == "FUTURES_SHORT" && marketType != "linear_perp" && marketType != "linear_perpetual" { return nil, "futures_short_requires_linear_perpetual_market" }

	latest1h := c1h[len(c1h)-1]
	prior1h := c1h[len(c1h)-cfg.StructureLookback-1 : len(c1h)-1]
	var structure float64
	if action == "SPOT_LONG" {
		structure = maxHigh(prior1h)
		if latest1h.Close <= structure { return nil, "1h_bullish_structure_not_confirmed" }
	} else {
		structure = minLow(prior1h)
		if latest1h.Close >= structure { return nil, "1h_bearish_structure_not_confirmed" }
	}

	latest15m := c15m[len(c15m)-1]
	prior15m := c15m[len(c15m)-cfg.VolumeLookback-1 : len(c15m)-1]
	avgVol := averageVolume(prior15m)
	if avgVol <= 0 || latest15m.Volume/avgVol < cfg.MinimumVolumeRatio {
		return nil, "15m_volume_confirmation_missing"
	}
	if action == "SPOT_LONG" && latest15m.Close <= maxHigh(prior15m) {
		return nil, "15m_breakout_confirmation_missing"
	}
	if action == "FUTURES_SHORT" && latest15m.Close >= minLow(prior15m) {
		return nil, "15m_breakdown_confirmation_missing"
	}
	latest5m := c5m[len(c5m)-1]
	if latest5m.Close <= 0 { return nil, "5m_execution_reference_invalid" }

	candidateID := fmt.Sprintf("%s:%s:%s:%s:%d", SchemaVersion, op.Exchange, op.Symbol, action, latest15m.TimestampMs)
	return &Candidate{
		SchemaVersion: SchemaVersion, CandidateID: candidateID,
		OpportunityID: op.OpportunityID, Exchange: op.Exchange, Symbol: op.Symbol,
		MarketType: op.MarketType, Action: action, Regime: regime,
		Reason: "4h_regime_1h_structure_15m_breakout_volume_confirmed",
		ReferencePrice: latest5m.Close, SignalTimestampMs: latest15m.TimestampMs,
		GeneratedAtMs: nowMs, ExpiresAtMs: now.Add(cfg.CandidateTTL).UnixMilli(),
		HedgeStatus: op.HedgeStatus, HedgeReason: op.HedgeReason,
	}, ""
}

func closedCandles(input []Candle, required int, interval time.Duration, now time.Time, maxStale time.Duration) ([]Candle, string) {
	if required < 1 { return nil, "invalid_required_candle_count" }
	candles := make([]Candle, 0, len(input))
	for _, c := range input {
		if !c.Closed { continue }
		if c.TimestampMs <= 0 || !finitePositive(c.Open) || !finitePositive(c.High) ||
			!finitePositive(c.Low) || !finitePositive(c.Close) || !finitePositive(c.Volume) ||
			c.High < math.Max(c.Open, c.Close) || c.Low > math.Min(c.Open, c.Close) || c.High < c.Low {
			return nil, "candle_invalid"
		}
		candles = append(candles, c)
	}
	sort.Slice(candles, func(i,j int) bool { return candles[i].TimestampMs < candles[j].TimestampMs })
	if len(candles) < required { return nil, "candle_history_insufficient" }
	for i := 1; i < len(candles); i++ {
		if candles[i].TimestampMs <= candles[i-1].TimestampMs { return nil, "candle_timestamps_not_increasing" }
	}
	last := candles[len(candles)-1]
	age := now.UnixMilli() - (last.TimestampMs + interval.Milliseconds())
	if age < -1000 || (maxStale > 0 && time.Duration(age)*time.Millisecond > maxStale) {
		return nil, "candle_stale_or_future"
	}
	return candles, ""
}

func ema(values []float64, period int) float64 {
	if period < 1 || len(values) < period { return 0 }
	k := 2.0 / float64(period+1)
	value := values[0]
	for _, v := range values[1:] { value = v*k + value*(1-k) }
	return value
}
func closes(c []Candle) []float64 { out:=make([]float64,len(c)); for i,v:=range c { out[i]=v.Close }; return out }
func maxHigh(c []Candle) float64 { v:=0.0; for _,x:=range c { if x.High>v {v=x.High} }; return v }
func minLow(c []Candle) float64 { v:=math.Inf(1); for _,x:=range c { if x.Low<v {v=x.Low} }; return v }
func averageVolume(c []Candle) float64 { if len(c)==0{return 0}; s:=0.0; for _,x:=range c{s+=x.Volume}; return s/float64(len(c)) }
func finitePositive(v float64) bool { return !math.IsNaN(v) && !math.IsInf(v,0) && v>0 }

var ErrInvalidOpportunity = errors.New("invalid directional opportunity")
