package sink

import (
	"context"
	"encoding/json"
	"errors"
	"strconv"
	"strings"
	"sync"
	"time"

	"nafaz_arb/internal/domain"
)

var ErrKeyNotFound = errors.New("key not found")

type KVStore interface {
	Get(ctx context.Context, key string) (string, error)
	SetTTL(ctx context.Context, key, value string, ttl time.Duration) error
	Del(ctx context.Context, key string) error
	Publish(ctx context.Context, channel, payload string) error
	HSet(ctx context.Context, key string, fields map[string]string) error
	HIncrBy(ctx context.Context, key, field string, delta int64) (int64, error)
}

type memEntry struct {
	value     string
	expiresAt time.Time
}

type MemoryKVStore struct {
	mu        sync.RWMutex
	nowFunc   func() time.Time
	kv        map[string]memEntry
	hashes    map[string]map[string]string
	published map[string][]string
}

func NewMemoryKVStore() *MemoryKVStore {
	return &MemoryKVStore{
		nowFunc:   time.Now,
		kv:        make(map[string]memEntry),
		hashes:    make(map[string]map[string]string),
		published: make(map[string][]string),
	}
}

func (m *MemoryKVStore) SetClock(nowFunc func() time.Time) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.nowFunc = nowFunc
}

func (m *MemoryKVStore) Get(_ context.Context, key string) (string, error) {
	m.mu.RLock()
	entry, ok := m.kv[key]
	now := m.nowFunc()
	m.mu.RUnlock()
	if !ok {
		return "", ErrKeyNotFound
	}
	if !entry.expiresAt.IsZero() && !now.Before(entry.expiresAt) {
		m.mu.Lock()
		delete(m.kv, key)
		m.mu.Unlock()
		return "", ErrKeyNotFound
	}
	return entry.value, nil
}

// SetNXTTL stores value only when key does not exist. The check and write are atomic.
func (m *MemoryKVStore) SetNXTTL(_ context.Context, key, value string, ttl time.Duration) (bool, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	now := m.nowFunc()
	if entry, ok := m.kv[key]; ok && (entry.expiresAt.IsZero() || now.Before(entry.expiresAt)) {
		return false, nil
	}
	var exp time.Time
	if ttl > 0 { exp = now.Add(ttl) }
	m.kv[key] = memEntry{value: value, expiresAt: exp}
	return true, nil
}

func (m *MemoryKVStore) SetTTL(_ context.Context, key, value string, ttl time.Duration) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	var exp time.Time
	if ttl > 0 {
		exp = m.nowFunc().Add(ttl)
	}
	m.kv[key] = memEntry{value: value, expiresAt: exp}
	return nil
}

func (m *MemoryKVStore) Del(_ context.Context, key string) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	delete(m.kv, key)
	delete(m.hashes, key)
	return nil
}

func (m *MemoryKVStore) Publish(_ context.Context, channel, payload string) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.published[channel] = append(m.published[channel], payload)
	return nil
}

func (m *MemoryKVStore) HSet(_ context.Context, key string, fields map[string]string) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	if _, ok := m.hashes[key]; !ok {
		m.hashes[key] = make(map[string]string)
	}
	for k, v := range fields {
		m.hashes[key][k] = v
	}
	return nil
}

func (m *MemoryKVStore) HIncrBy(_ context.Context, key, field string, delta int64) (int64, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if _, ok := m.hashes[key]; !ok {
		m.hashes[key] = make(map[string]string)
	}
	var curr int64
	if raw, exists := m.hashes[key][field]; exists {
		parsed, err := strconv.ParseInt(raw, 10, 64)
		if err != nil {
			return 0, err
		}
		curr = parsed
	}
	next := curr + delta
	m.hashes[key][field] = strconv.FormatInt(next, 10)
	return next, nil
}

func (m *MemoryKVStore) PublishedMessages(channel string) []string {
	m.mu.RLock()
	defer m.mu.RUnlock()
	msgs := m.published[channel]
	out := make([]string, len(msgs))
	copy(out, msgs)
	return out
}

func (m *MemoryKVStore) GetHash(key string) map[string]string {
	m.mu.RLock()
	defer m.mu.RUnlock()
	h, ok := m.hashes[key]
	if !ok {
		return nil
	}
	out := make(map[string]string, len(h))
	for k, v := range h {
		out[k] = v
	}
	return out
}

func (c *RESPClient) Get(ctx context.Context, key string) (string, error) {
	str, _, isNil, err := c.execCommand(ctx, "GET", key)
	if err != nil {
		return "", err
	}
	if isNil {
		return "", ErrKeyNotFound
	}
	return str, nil
}

// SetNXTTL uses Redis SET NX PX so concurrent scanner replicas cannot publish the same candidate twice.
func (c *RESPClient) SetNXTTL(ctx context.Context, key, value string, ttl time.Duration) (bool, error) {
	ms := ttl.Milliseconds()
	if ms <= 0 { return false, errors.New("SET NX requires a positive TTL") }
	_, _, isNil, err := c.execCommand(ctx, "SET", key, value, "NX", "PX", strconv.FormatInt(ms, 10))
	if err != nil { return false, err }
	return !isNil, nil
}

func (c *RESPClient) SetTTL(ctx context.Context, key, value string, ttl time.Duration) error {
	ms := ttl.Milliseconds()
	if ms <= 0 {
		_, _, _, err := c.execCommand(ctx, "SET", key, value)
		return err
	}
	_, _, _, err := c.execCommand(ctx, "SET", key, value, "PX", strconv.FormatInt(ms, 10))
	return err
}

func (c *RESPClient) Del(ctx context.Context, key string) error {
	_, _, _, err := c.execCommand(ctx, "DEL", key)
	return err
}

func (c *RESPClient) Publish(ctx context.Context, channel, payload string) error {
	_, _, _, err := c.execCommand(ctx, "PUBLISH", channel, payload)
	return err
}

func (c *RESPClient) HSet(ctx context.Context, key string, fields map[string]string) error {
	if len(fields) == 0 {
		return nil
	}
	args := make([]string, 0, 2+len(fields)*2)
	args = append(args, "HSET", key)
	for k, v := range fields {
		args = append(args, k, v)
	}
	_, _, _, err := c.execCommand(ctx, args...)
	return err
}

func (c *RESPClient) HIncrBy(ctx context.Context, key, field string, delta int64) (int64, error) {
	_, val, _, err := c.execCommand(ctx, "HINCRBY", key, field, strconv.FormatInt(delta, 10))
	return val, err
}

// AcquireRateLimit atomically consumes weighted tokens from a Redis-backed token bucket.
// The bucket and cooldown keys are shared by Go Scanner and Python executor processes.
func (c *RESPClient) AcquireRateLimit(ctx context.Context, key string, rate, burst, cost float64) (time.Duration, error) {
	if rate <= 0 || burst <= 0 || cost <= 0 { return 0, errors.New("rate, burst and cost must be positive") }
	parts := strings.Split(key, ":")
	if len(parts) < 5 { return 0, errors.New("invalid shared rate-limit key") }
	metricsKey := "nafaz:rl:metrics:v1:" + parts[3] + ":" + parts[4]
	const script = `local cooldown = redis.call('PTTL', KEYS[2])
if cooldown > 0 then return cooldown end
local tm = redis.call('TIME')
local now = tonumber(tm[1]) * 1000 + math.floor(tonumber(tm[2]) / 1000)
local vals = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(vals[1])
local ts = tonumber(vals[2])
local rate = tonumber(ARGV[1])
local burst = tonumber(ARGV[2])
local cost = tonumber(ARGV[3])
if tokens == nil then tokens = burst end
if ts == nil then ts = now end
tokens = math.min(burst, tokens + math.max(0, now - ts) * rate / 1000)
local wait = 0
if tokens >= cost then tokens = tokens - cost; redis.call('HINCRBY', KEYS[3], 'requests', 1) else wait = math.ceil((cost - tokens) * 1000 / rate); redis.call('HINCRBY', KEYS[3], 'throttled', 1) end
redis.call('HSET', KEYS[1], 'tokens', tokens, 'ts', now)
redis.call('PEXPIRE', KEYS[1], math.max(1000, math.ceil(burst * 2000 / rate)))
return wait`
	_, waitMs, _, err := c.execCommand(ctx, "EVAL", script, "3", key, key+":cooldown", metricsKey,
		strconv.FormatFloat(rate, 'f', 6, 64), strconv.FormatFloat(burst, 'f', 6, 64), strconv.FormatFloat(cost, 'f', 6, 64))
	if err != nil { return 0, err }
	if waitMs < 0 { waitMs = 0 }
	return time.Duration(waitMs) * time.Millisecond, nil
}

// SetRateLimitCooldown publishes an exchange Retry-After cooldown to all processes.
func (c *RESPClient) SetRateLimitCooldown(ctx context.Context, key string, duration time.Duration) error {
	if duration <= 0 { return nil }
	if err := c.SetTTL(ctx, key+":cooldown", "1", duration); err != nil { return err }
	parts := strings.Split(key, ":")
	if len(parts) >= 5 {
		metricsKey := "nafaz:rl:metrics:v1:" + parts[3] + ":" + parts[4]
		_, err := c.HIncrBy(ctx, metricsKey, "rate_limited", 1)
		return err
	}
	return nil
}

type SignalPublisher struct {
	store            KVStore
	dedupCooldown    time.Duration
	minYieldDelta    float64
	dryRun           bool
	publishedCountMu sync.Mutex
	publishedCount   int64
	droppedCount     int64
	needsReset       bool
}

func NewSignalPublisher(store KVStore, cfg domain.EngineConfig) *SignalPublisher {
	cooldown := time.Duration(cfg.DedupCooldownSec) * time.Second
	if cooldown <= 0 {
		cooldown = 300 * time.Second
	}
	return &SignalPublisher{
		store:         store,
		dedupCooldown: cooldown,
		minYieldDelta: cfg.MinYieldDelta,
		dryRun:        cfg.DryRun,
	}
}

func (p *SignalPublisher) PublishSignal(ctx context.Context, sig domain.SignalPayload) (bool, error) {
	if err := sig.Validate(); err != nil {
		return false, err
	}

	redisDedupKey := domain.KeyPrefixCoreDedup + sig.DedupKey
	existingVal, err := p.store.Get(ctx, redisDedupKey)
	if err != nil && !errors.Is(err, ErrKeyNotFound) {
		return false, err
	}

	if err == nil {
		oldYield, parseErr := strconv.ParseFloat(existingVal, 64)
		if parseErr == nil {
			if sig.Metrics.NetDailyYield-oldYield < p.minYieldDelta {
				p.publishedCountMu.Lock()
				p.droppedCount++
				p.publishedCountMu.Unlock()
				return false, nil
			}
		}
	}

	yieldStr := strconv.FormatFloat(sig.Metrics.NetDailyYield, 'f', 8, 64)
	if err := p.store.SetTTL(ctx, redisDedupKey, yieldStr, p.dedupCooldown); err != nil {
		return false, err
	}

	rawJSON, err := json.Marshal(sig)
	if err != nil {
		return false, err
	}

	if err := p.store.Publish(ctx, domain.KeyCoreSignals, string(rawJSON)); err != nil {
		return false, err
	}

	p.publishedCountMu.Lock()
	p.publishedCount++
	p.publishedCountMu.Unlock()
	return true, nil
}

func (p *SignalPublisher) PublishBatch(ctx context.Context, signals []domain.SignalPayload) (int, error) {
	published := 0
	for _, sig := range signals {
		ok, err := p.PublishSignal(ctx, sig)
		if err != nil {
			return published, err
		}
		if ok {
			published++
		}
	}
	return published, nil
}

func (p *SignalPublisher) UpdateExchangeHealth(ctx context.Context, cex, status string, lastPingMs int64, activeSymbols, http429Count int) error {
	key := domain.KeyPrefixMetaExchange + cex
	fields := map[string]string{
		"status":               status,
		"last_ping_ms":         strconv.FormatInt(lastPingMs, 10),
		"active_symbols_count": strconv.Itoa(activeSymbols),
		"http_429_count":       strconv.Itoa(http429Count),
	}
	return p.store.HSet(ctx, key, fields)
}

func (p *SignalPublisher) UpdateCollateralSnapshot(ctx context.Context, snap *domain.CollateralSnapshot) error {
	if snap == nil {
		return errors.New("collateral snapshot is nil")
	}
	key := domain.KeyPrefixMetaCollateral + snap.Exchange
	fields := make(map[string]string, len(snap.AssetRatios)+1)
	fields["timestamp_ms"] = strconv.FormatInt(snap.TimestampMs, 10)
	for asset, ratio := range snap.AssetRatios {
		fields[asset] = strconv.FormatFloat(ratio, 'f', 4, 64)
	}
	return p.store.HSet(ctx, key, fields)
}

func (p *SignalPublisher) ResetRejectionStats(ctx context.Context) error {
	p.publishedCountMu.Lock()
	p.needsReset = true
	p.publishedCountMu.Unlock()
	if err := p.store.Del(ctx, domain.KeyMetaRejectionStats); err != nil {
		return err
	}
	p.publishedCountMu.Lock()
	p.needsReset = false
	p.publishedCountMu.Unlock()
	return nil
}

func (p *SignalPublisher) RecordRejectionStats(ctx context.Context, stats map[string]int64) error {
	p.publishedCountMu.Lock()
	needsReset := p.needsReset
	p.publishedCountMu.Unlock()
	if needsReset {
		if err := p.store.Del(ctx, domain.KeyMetaRejectionStats); err != nil {
			return err
		}
		p.publishedCountMu.Lock()
		p.needsReset = false
		p.publishedCountMu.Unlock()
	}
	for reason, count := range stats {
		if count <= 0 {
			continue
		}
		if _, err := p.store.HIncrBy(ctx, domain.KeyMetaRejectionStats, reason, count); err != nil {
			return err
		}
	}
	return nil
}

func (p *SignalPublisher) Stats() (published int64, dropped int64) {
	p.publishedCountMu.Lock()
	defer p.publishedCountMu.Unlock()
	return p.publishedCount, p.droppedCount
}
