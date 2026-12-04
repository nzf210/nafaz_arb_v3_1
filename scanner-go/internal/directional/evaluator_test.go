package directional

import (
	"testing"
	"time"
)

func series(start int64, count int, interval time.Duration, base, step float64) []Candle {
	out := make([]Candle, count)
	for i := range out {
		close := base + float64(i)*step
		out[i] = Candle{TimestampMs:start+int64(i)*interval.Milliseconds(), Open:close-step/2,
			High:close+step, Low:close-step, Close:close, Volume:100, Closed:true}
	}
	return out
}

func validOpportunity(now time.Time) Opportunity {
	return Opportunity{
		OpportunityID:"opp-1", Exchange:"okx", Symbol:"BTC/USDT", MarketType:"spot",
		HedgeStatus:"rejected", HedgeReason:"spread_below_minimum",
		MarketData:MarketData{SnapshotTimestampMs:now.UnixMilli(), Candles:map[string][]Candle{
			"4h":series(now.Add(-200*4*time.Hour).UnixMilli(), 80, 4*time.Hour, 100, 1),
			"1h":series(now.Add(-30*time.Hour).UnixMilli(), 30, time.Hour, 100, 1),
			"15m":series(now.Add(-10*time.Hour).UnixMilli(), 40, 15*time.Minute, 100, 1),
			"5m":series(now.Add(-20*time.Minute).UnixMilli(), 4, 5*time.Minute, 130, 0.1),
		}},
	}
}

func TestEvaluateAllowsHedgeRejectedOpportunity(t *testing.T) {
	now:=time.UnixMilli(1_800_000_000_000)
	op:=validOpportunity(now)
	op.MarketData.Candles["15m"][len(op.MarketData.Candles["15m"])-1].Volume = 150
	got, reason:= (Evaluator{Config:DefaultConfig()}).Evaluate(op,now)
	if reason!="" { t.Fatalf("unexpected rejection: %s",reason) }
	if got==nil || got.Action!="SPOT_LONG" { t.Fatalf("expected Spot LONG candidate, got %#v",got) }
	if got.HedgeStatus!="rejected" || got.HedgeReason!="spread_below_minimum" {
		t.Fatalf("hedge disposition must be retained as metadata: %#v",got)
	}
}

func TestEvaluateRejectsStaleSnapshot(t *testing.T) {
	now:=time.UnixMilli(1_800_000_000_000)
	op:=validOpportunity(now)
	op.MarketData.SnapshotTimestampMs=now.Add(-time.Minute).UnixMilli()
	if got,reason:=(Evaluator{Config:DefaultConfig()}).Evaluate(op,now); got!=nil || reason!="market_snapshot_stale_or_future" {
		t.Fatalf("expected stale snapshot rejection, got=%#v reason=%s",got,reason)
	}
}

func TestEvaluateRejectsMissingClosedCandles(t *testing.T) {
	now:=time.UnixMilli(1_800_000_000_000)
	op:=validOpportunity(now)
	op.MarketData.Candles["15m"]=nil
	if got,reason:=(Evaluator{Config:DefaultConfig()}).Evaluate(op,now); got!=nil || reason!="15m_candle_history_insufficient" {
		t.Fatalf("expected missing 15m history rejection, got=%#v reason=%s",got,reason)
	}
}
