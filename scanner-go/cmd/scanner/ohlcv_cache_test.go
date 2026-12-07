package main

import (
	"context"
	"errors"
	"testing"
	"time"

	"nafaz_arb/internal/domain"
)

type stubOHLCVProvider struct {
	calls int
	rows  []domain.OHLCVCandle
	err   error
}

func (s *stubOHLCVProvider) FetchOHLCV(_ context.Context, _ domain.CanonSymbol, _ string, _ int) ([]domain.OHLCVCandle, error) {
	s.calls++
	return s.rows, s.err
}

func sym(t *testing.T, base string) domain.CanonSymbol {
	t.Helper()
	parsed, err := domain.NewCanonSymbol(base, domain.MarketTypeSpot)
	if err != nil {
		t.Fatalf("canon symbol %s: %v", base, err)
	}
	return parsed
}

func TestOHLCVCacheReusesRowsUntilCandleBoundary(t *testing.T) {
	cache := newOHLCVCache()
	provider := &stubOHLCVProvider{rows: []domain.OHLCVCandle{{TimestampMs: 1, Close: 1}}}
	symbol := sym(t, "BTC")
	// 10:05 -> next 4h boundary is 12:00, so a second fetch inside the window must not hit the venue.
	now := time.Date(2026, 12, 6, 10, 5, 0, 0, time.UTC)

	for i := 0; i < 3; i++ {
		rows, err := cache.fetch(context.Background(), provider, "mexc", symbol, "4h", 80, now)
		if err != nil || len(rows) != 1 {
			t.Fatalf("fetch %d rows=%d err=%v", i, len(rows), err)
		}
	}
	if provider.calls != 1 {
		t.Fatalf("expected 1 venue call inside the candle window, got %d", provider.calls)
	}

	// After the boundary the cache must refetch.
	later := time.Date(2026, 12, 6, 12, 0, 1, 0, time.UTC)
	if _, err := cache.fetch(context.Background(), provider, "mexc", symbol, "4h", 80, later); err != nil {
		t.Fatalf("post-boundary fetch: %v", err)
	}
	if provider.calls != 2 {
		t.Fatalf("expected refetch after candle boundary, got %d calls", provider.calls)
	}
}

func TestOHLCVCacheDoesNotCacheErrorsOrEmpty(t *testing.T) {
	cache := newOHLCVCache()
	now := time.Date(2026, 12, 6, 10, 5, 0, 0, time.UTC)
	symbol := sym(t, "BTC")

	failing := &stubOHLCVProvider{err: errors.New("venue down")}
	if _, err := cache.fetch(context.Background(), failing, "mexc", symbol, "5m", 30, now); err == nil {
		t.Fatal("expected error to propagate")
	}
	failing.err, failing.rows = nil, []domain.OHLCVCandle{{TimestampMs: 2, Close: 2}}
	if rows, err := cache.fetch(context.Background(), failing, "mexc", symbol, "5m", 30, now); err != nil || len(rows) != 1 {
		t.Fatalf("retry after error rows=%d err=%v", len(rows), err)
	}
	if failing.calls != 2 {
		t.Fatalf("expected retry after error, got %d calls", failing.calls)
	}

	empty := &stubOHLCVProvider{}
	other := sym(t, "ETH")
	for i := 0; i < 2; i++ {
		if _, err := cache.fetch(context.Background(), empty, "mexc", other, "1h", 30, now); err != nil {
			t.Fatalf("empty fetch %d: %v", i, err)
		}
	}
	if empty.calls != 2 {
		t.Fatalf("empty responses must not be cached, got %d calls", empty.calls)
	}
}

func TestOHLCVCacheIsolatesExchangeAndTimeframe(t *testing.T) {
	cache := newOHLCVCache()
	now := time.Date(2026, 12, 6, 10, 5, 0, 0, time.UTC)
	symbol := sym(t, "BTC")

	okx := &stubOHLCVProvider{rows: []domain.OHLCVCandle{{TimestampMs: 1, Close: 1}}}
	mexc := &stubOHLCVProvider{rows: []domain.OHLCVCandle{{TimestampMs: 2, Close: 2}}}

	if _, err := cache.fetch(context.Background(), okx, "okx", symbol, "4h", 80, now); err != nil {
		t.Fatal(err)
	}
	if _, err := cache.fetch(context.Background(), mexc, "mexc", symbol, "4h", 80, now); err != nil {
		t.Fatal(err)
	}
	if okx.calls != 1 || mexc.calls != 1 {
		t.Fatalf("exchange caches must be isolated: okx=%d mexc=%d", okx.calls, mexc.calls)
	}

	// Same exchange, different timeframe must fetch separately.
	if _, err := cache.fetch(context.Background(), okx, "okx", symbol, "1h", 30, now); err != nil {
		t.Fatal(err)
	}
	if okx.calls != 2 {
		t.Fatalf("timeframes must be isolated, got %d calls", okx.calls)
	}
}

func TestOHLCVCacheSortsAscending(t *testing.T) {
	cache := newOHLCVCache()
	// OKX returns candles newest-first; the directional snapshot contract
	// requires strictly increasing timestamps.
	provider := &stubOHLCVProvider{rows: []domain.OHLCVCandle{
		{TimestampMs: 300}, {TimestampMs: 100}, {TimestampMs: 200},
	}}
	now := time.Date(2026, 12, 6, 10, 5, 0, 0, time.UTC)
	rows, err := cache.fetch(context.Background(), provider, "okx", sym(t, "BTC"), "4h", 80, now)
	if err != nil {
		t.Fatal(err)
	}
	if len(rows) != 3 || rows[0].TimestampMs != 100 || rows[1].TimestampMs != 200 || rows[2].TimestampMs != 300 {
		t.Fatalf("rows must be sorted ascending by timestamp, got %v", rows)
	}
	// The cache must store the sorted rows, not the raw venue order.
	cached, ok := cache.get(ohlcvCacheKey("okx", sym(t, "BTC"), "4h"), now)
	if !ok || cached[0].TimestampMs != 100 {
		t.Fatalf("cached rows must be sorted, got %v", cached)
	}
}
