package main

import (
	"context"
	"sort"
	"sync"
	"time"

	"nafaz_arb/internal/adapter"
	"nafaz_arb/internal/domain"
)

// ohlcvCache reuses fetched candles until the next candle of that timeframe
// would close. The publisher refetches all four timeframes for every market on
// each cycle, which burns the shared venue rate budget and makes MEXC requests
// hit the poll deadline; a 4h candle only changes once every four hours.
type ohlcvCache struct {
	mu      sync.Mutex
	entries map[string]ohlcvCacheEntry
}

type ohlcvCacheEntry struct {
	rows    []domain.OHLCVCandle
	expires time.Time
}

var timeframeIntervals = map[string]time.Duration{
	"1d":  24 * time.Hour,
	"4h":  4 * time.Hour,
	"1h":  time.Hour,
	"15m": 15 * time.Minute,
	"5m":  5 * time.Minute,
}

func newOHLCVCache() *ohlcvCache {
	return &ohlcvCache{entries: make(map[string]ohlcvCacheEntry)}
}

// expiryFor returns the next candle boundary for the timeframe. Cached rows
// stay valid until a new candle can exist, and never longer.
func expiryFor(tf string, now time.Time) time.Time {
	interval, ok := timeframeIntervals[tf]
	if !ok {
		return now
	}
	ms := interval.Milliseconds()
	next := (now.UnixMilli()/ms + 1) * ms
	return time.UnixMilli(next)
}

func ohlcvCacheKey(exchange string, symbol domain.CanonSymbol, tf string) string {
	return exchange + "|" + string(symbol) + "|" + tf
}

func (c *ohlcvCache) get(key string, now time.Time) ([]domain.OHLCVCandle, bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	entry, ok := c.entries[key]
	if !ok || !now.Before(entry.expires) {
		return nil, false
	}
	return entry.rows, true
}

func (c *ohlcvCache) put(key string, rows []domain.OHLCVCandle, expires time.Time) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.entries[key] = ohlcvCacheEntry{rows: rows, expires: expires}
}

// fetch returns cached candles when still valid, otherwise fetches and caches
// them. Errors are never cached so a failed timeframe retries next cycle.
func (c *ohlcvCache) fetch(
	ctx context.Context,
	provider adapter.OHLCVProvider,
	exchange string,
	symbol domain.CanonSymbol,
	tf string,
	limit int,
	now time.Time,
) ([]domain.OHLCVCandle, error) {
	key := ohlcvCacheKey(exchange, symbol, tf)
	if rows, ok := c.get(key, now); ok {
		return rows, nil
	}
	rows, err := provider.FetchOHLCV(ctx, symbol, tf, limit)
	if err != nil || len(rows) == 0 {
		return rows, err
	}
	// Venues return candles newest-first (OKX) or unordered (MEXC contract
	// kline); the directional snapshot contract requires strictly increasing
	// timestamps, so normalize once here for every adapter and timeframe.
	sort.Slice(rows, func(i, j int) bool { return rows[i].TimestampMs < rows[j].TimestampMs })
	c.put(key, rows, expiryFor(tf, now))
	return rows, nil
}
