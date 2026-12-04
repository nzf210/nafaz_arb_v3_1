package engine

import (
	"math"
	"testing"

	"nafaz_arb/internal/domain"
)

func TestComputeVWAPRejectsNonFiniteInputs(t *testing.T) {
	validBook := func() *domain.OrderBookSnapshot {
		return &domain.OrderBookSnapshot{
			Bids: []domain.OrderBookLevel{{Price: 99, Quantity: 2}},
			Asks: []domain.OrderBookLevel{{Price: 101, Quantity: 2}},
		}
	}

	tests := []struct {
		name string
		book *domain.OrderBookSnapshot
		notional float64
	}{
		{name: "NaN target notional", book: validBook(), notional: math.NaN()},
		{name: "infinite target notional", book: validBook(), notional: math.Inf(1)},
		{name: "NaN best bid", book: func() *domain.OrderBookSnapshot { b := validBook(); b.Bids[0].Price = math.NaN(); return b }(), notional: 10},
		{name: "infinite best ask", book: func() *domain.OrderBookSnapshot { b := validBook(); b.Asks[0].Price = math.Inf(1); return b }(), notional: 10},
		{name: "NaN depth price", book: func() *domain.OrderBookSnapshot { b := validBook(); b.Asks[0].Price = math.NaN(); return b }(), notional: 10},
		{name: "infinite depth quantity", book: func() *domain.OrderBookSnapshot { b := validBook(); b.Asks[0].Quantity = math.Inf(1); return b }(), notional: 10},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			if result, err := ComputeVWAP(tt.book, domain.ActionBuySpot, tt.notional); err == nil {
				t.Fatalf("expected invalid numeric input to be rejected, got %+v", result)
			}
		})
	}
}

func FuzzComputeVWAPFiniteResults(f *testing.F) {
	f.Add(99.0, 101.0, 101.0, 2.0, 10.0)
	f.Add(math.NaN(), 101.0, 101.0, 2.0, 10.0)
	f.Add(99.0, math.Inf(1), 101.0, 2.0, 10.0)
	f.Add(99.0, 101.0, math.Inf(1), 2.0, 10.0)
	f.Add(99.0, 101.0, 101.0, math.NaN(), 10.0)
	f.Add(99.0, 101.0, 101.0, 2.0, math.Inf(1))

	f.Fuzz(func(t *testing.T, bid, ask, levelPrice, levelQty, notional float64) {
		book := &domain.OrderBookSnapshot{
			Bids: []domain.OrderBookLevel{{Price: bid, Quantity: 1}},
			Asks: []domain.OrderBookLevel{{Price: ask, Quantity: 1}, {Price: levelPrice, Quantity: levelQty}},
		}
		result, err := ComputeVWAP(book, domain.ActionBuySpot, notional)
		if err != nil {
			return
		}
		values := []float64{result.VWAPPrice, result.MidPrice, result.Slippage, result.BaseQty}
		for _, value := range values {
			if math.IsNaN(value) || math.IsInf(value, 0) {
				t.Fatalf("successful VWAP returned non-finite value: %+v", result)
			}
		}
		if result.VWAPPrice <= 0 || result.MidPrice <= 0 || result.Slippage < 0 || result.BaseQty <= 0 {
			t.Fatalf("successful VWAP violated positivity invariants: %+v", result)
		}
	})
}
