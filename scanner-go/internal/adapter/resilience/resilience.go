package resilience

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"math/rand"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"nafaz_arb/internal/domain"
)

var (
	ErrCircuitOpen = errors.New("circuit breaker is open")
	ErrRateLimited = errors.New("rate limited")
)

type State string

const (
	StateClosed   State = "CLOSED"
	StateOpen     State = "OPEN"
	StateHalfOpen State = "HALF_OPEN"
)

// RateLimiter is a weighted, process-wide token bucket for one exchange client.
// A small burst prevents startup spikes; cooldown and penalty state are shared by
// every endpoint using this client.
type RateLimiter struct {
	mu                 sync.Mutex
	baseRPS            float64
	rps                float64
	tokens             float64
	maxTokens          float64
	lastRefill         time.Time
	pauseUntil         time.Time
	penaltyLevel       int
	successSincePenalty int
}

func NewRateLimiter(rps float64) *RateLimiter {
	return NewRateLimiterWithBurst(rps, 1)
}

func NewRateLimiterWithBurst(rps, burst float64) *RateLimiter {
	if rps <= 0 || math.IsNaN(rps) || math.IsInf(rps, 0) {
		rps = 5
	}
	if burst <= 0 || math.IsNaN(burst) || math.IsInf(burst, 0) {
		burst = 1
	}
	if burst < 1 {
		burst = 1
	}
	return &RateLimiter{
		baseRPS:    rps,
		rps:        rps,
		tokens:     burst,
		maxTokens:  burst,
		lastRefill: time.Now(),
	}
}

func (rl *RateLimiter) refillLocked(now time.Time) {
	if !now.After(rl.lastRefill) {
		return
	}
	rl.tokens += now.Sub(rl.lastRefill).Seconds() * rl.rps
	if rl.tokens > rl.maxTokens {
		rl.tokens = rl.maxTokens
	}
	rl.lastRefill = now
}

func (rl *RateLimiter) Allow() bool {
	return rl.AllowWeight(1)
}

func (rl *RateLimiter) AllowWeight(weight float64) bool {
	if weight <= 0 {
		weight = 1
	}
	rl.mu.Lock()
	defer rl.mu.Unlock()
	now := time.Now()
	rl.refillLocked(now)
	if now.Before(rl.pauseUntil) || rl.tokens < weight {
		return false
	}
	rl.tokens -= weight
	return true
}

// Wait accepts an optional request weight. Existing callers remain compatible.
func (rl *RateLimiter) Wait(ctx context.Context, weights ...float64) error {
	weight := 1.0
	if len(weights) > 0 && weights[0] > 0 {
		weight = weights[0]
	}
	if weight > rl.maxTokens {
		return fmt.Errorf("request weight %.2f exceeds rate-limit burst %.2f", weight, rl.maxTokens)
	}
	for {
		rl.mu.Lock()
		now := time.Now()
		rl.refillLocked(now)
		var waitDur time.Duration
		if now.Before(rl.pauseUntil) {
			waitDur = time.Until(rl.pauseUntil)
		} else if rl.tokens >= weight {
			rl.tokens -= weight
			rl.mu.Unlock()
			return nil
		} else {
			waitDur = time.Duration(((weight - rl.tokens) / rl.rps) * float64(time.Second))
		}
		rl.mu.Unlock()

		if waitDur < time.Millisecond {
			waitDur = time.Millisecond
		}
		timer := time.NewTimer(waitDur)
		select {
		case <-ctx.Done():
			timer.Stop()
			return ctx.Err()
		case <-timer.C:
		}
	}
}

// RecordRateLimit pauses all requests for this exchange and reduces its effective
// rate. Repeated limits progressively increase the cooldown; sustained success
// gradually restores the configured rate.
func (rl *RateLimiter) RecordRateLimit(retryAfter time.Duration) {
	rl.mu.Lock()
	defer rl.mu.Unlock()
	rl.penaltyLevel++
	rl.successSincePenalty = 0
	if rl.penaltyLevel > 5 {
		rl.penaltyLevel = 5
	}
	rl.rps = rl.baseRPS / float64(1+rl.penaltyLevel)
	backoff := time.Second * time.Duration(1<<uint(rl.penaltyLevel-1))
	if backoff > 30*time.Second {
		backoff = 30 * time.Second
	}
	if retryAfter > backoff {
		backoff = retryAfter
	}
	until := time.Now().Add(backoff)
	if until.After(rl.pauseUntil) {
		rl.pauseUntil = until
	}
	// Discard accumulated tokens so a cooldown cannot be followed by a burst.
	rl.tokens = 0
	rl.lastRefill = until
}

func (rl *RateLimiter) RecordSuccess() {
	rl.mu.Lock()
	defer rl.mu.Unlock()
	if rl.penaltyLevel == 0 {
		return
	}
	rl.successSincePenalty++
	if rl.successSincePenalty >= 20 {
		rl.penaltyLevel--
		rl.successSincePenalty = 0
		rl.rps = rl.baseRPS / float64(1+rl.penaltyLevel)
	}
}

type CircuitBreaker struct {
	mu               sync.Mutex
	state            State
	failureThreshold int
	failures         int
	cooldown         time.Duration
	openedAt         time.Time
}

func NewCircuitBreaker(threshold int, cooldown time.Duration) *CircuitBreaker {
	if threshold <= 0 {
		threshold = 5
	}
	if cooldown <= 0 {
		cooldown = 10 * time.Second
	}
	return &CircuitBreaker{state: StateClosed, failureThreshold: threshold, cooldown: cooldown}
}

func (cb *CircuitBreaker) State() State {
	cb.mu.Lock()
	defer cb.mu.Unlock()
	if cb.state == StateOpen && time.Since(cb.openedAt) >= cb.cooldown {
		cb.state = StateHalfOpen
	}
	return cb.state
}

func (cb *CircuitBreaker) Allow() error {
	cb.mu.Lock()
	defer cb.mu.Unlock()
	if cb.state == StateOpen {
		if time.Since(cb.openedAt) >= cb.cooldown {
			cb.state = StateHalfOpen
			return nil
		}
		return ErrCircuitOpen
	}
	return nil
}

func (cb *CircuitBreaker) RecordSuccess() {
	cb.mu.Lock()
	defer cb.mu.Unlock()
	cb.failures = 0
	cb.state = StateClosed
}

func (cb *CircuitBreaker) RecordFailure() {
	cb.mu.Lock()
	defer cb.mu.Unlock()
	cb.failures++
	if cb.state == StateHalfOpen || cb.failures >= cb.failureThreshold {
		cb.state = StateOpen
		cb.openedAt = time.Now()
	}
}

type ClientConfig struct {
	RateLimitRPS            float64
	RateLimitBurst          float64
	MaxConcurrentRequests   int
	MaxRetries              int
	BaseBackoff             time.Duration
	CircuitBreakerThreshold int
	CircuitBreakerCooldown  time.Duration
	Timeout                 time.Duration
}

type Client struct {
	httpClient  *http.Client
	rateLimiter *RateLimiter
	breaker     *CircuitBreaker
	maxRetries  int
	baseBackoff time.Duration
	concurrency chan struct{}
	http429Cnt  atomic.Int64
}

func NewClient(cfg ClientConfig) *Client {
	timeout := cfg.Timeout
	if timeout <= 0 {
		timeout = 5 * time.Second
	}
	baseBackoff := cfg.BaseBackoff
	if baseBackoff <= 0 {
		baseBackoff = 250 * time.Millisecond
	}
	maxRetries := cfg.MaxRetries
	if maxRetries < 0 {
		maxRetries = 0
	}
	burst := cfg.RateLimitBurst
	if burst < 2 {
		burst = 2
	}
	maxConcurrent := cfg.MaxConcurrentRequests
	if maxConcurrent <= 0 {
		maxConcurrent = 2
	}
	return &Client{
		httpClient:  &http.Client{Timeout: timeout},
		rateLimiter: NewRateLimiterWithBurst(cfg.RateLimitRPS, burst),
		breaker:     NewCircuitBreaker(cfg.CircuitBreakerThreshold, cfg.CircuitBreakerCooldown),
		maxRetries:  maxRetries,
		baseBackoff: baseBackoff,
		concurrency: make(chan struct{}, maxConcurrent),
	}
}

func NewClientFromExchangeConfig(cfg domain.ExchangeConfig) *Client {
	maxRetries := cfg.MaxRetries
	if maxRetries <= 0 {
		maxRetries = 3
	}
	burst := cfg.RateLimitBurst
	if burst <= 0 {
		burst = 2
	}
	maxConcurrent := cfg.MaxConcurrentRequests
	if maxConcurrent <= 0 {
		maxConcurrent = 2
	}
	return NewClient(ClientConfig{
		RateLimitRPS:            cfg.RateLimitRPS,
		RateLimitBurst:          burst,
		MaxConcurrentRequests:   maxConcurrent,
		MaxRetries:              maxRetries,
		BaseBackoff:             250 * time.Millisecond,
		CircuitBreakerThreshold: cfg.CircuitBreakerThreshold,
		CircuitBreakerCooldown:  10 * time.Second,
		Timeout:                 5 * time.Second,
	})
}

func (c *Client) HTTP429Count() int64 { return c.http429Cnt.Load() }
func (c *Client) CircuitState() State { return c.breaker.State() }

func (c *Client) acquire(ctx context.Context) error {
	select {
	case c.concurrency <- struct{}{}:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}
func (c *Client) release() { <-c.concurrency }

func (c *Client) GetJSON(ctx context.Context, rawURL string) ([]byte, int, error) {
	return c.GetJSONWithWeight(ctx, rawURL, endpointWeight(rawURL))
}

func (c *Client) GetJSONWithWeight(ctx context.Context, rawURL string, weight float64) ([]byte, int, error) {
	if weight <= 0 {
		weight = 1
	}
	var lastErr error
	for attempt := 0; attempt <= c.maxRetries; attempt++ {
		if err := c.breaker.Allow(); err != nil {
			return nil, 0, err
		}
		// Reserve the rate-limit token before taking a scarce HTTP slot. Waiting
		// for pacing must not block unrelated requests from using free slots.
		if err := c.rateLimiter.Wait(ctx, weight); err != nil {
			return nil, 0, err
		}
		if err := c.acquire(ctx); err != nil {
			return nil, 0, err
		}

		req, err := http.NewRequestWithContext(ctx, http.MethodGet, rawURL, nil)
		if err != nil {
			c.release()
			return nil, 0, err
		}
		resp, err := c.httpClient.Do(req)
		if err != nil {
			c.release()
			c.breaker.RecordFailure()
			lastErr = err
			if attempt < c.maxRetries {
				if err := sleepWithBackoff(ctx, c.baseBackoff, attempt); err != nil {
					return nil, 0, err
				}
				continue
			}
			return nil, 0, lastErr
		}

		body, readErr := io.ReadAll(resp.Body)
		resp.Body.Close()
		c.release()
		if readErr != nil {
			c.breaker.RecordFailure()
			lastErr = readErr
			if attempt < c.maxRetries {
				if err := sleepWithBackoff(ctx, c.baseBackoff, attempt); err != nil {
					return nil, resp.StatusCode, err
				}
				continue
			}
			return nil, resp.StatusCode, lastErr
		}

		if resp.StatusCode == http.StatusTooManyRequests || (resp.StatusCode >= 200 && resp.StatusCode < 300 && isJSONRateLimited(body)) {
			c.http429Cnt.Add(1)
			c.breaker.RecordFailure()
			retryAfter := parseRetryAfter(resp.Header, time.Now())
			c.rateLimiter.RecordRateLimit(retryAfter)
			lastErr = fmt.Errorf("%w: status %d", ErrRateLimited, resp.StatusCode)
			if attempt < c.maxRetries {
				if err := sleepWithBackoff(ctx, c.baseBackoff, attempt); err != nil {
					return nil, resp.StatusCode, err
				}
				continue
			}
			return body, resp.StatusCode, lastErr
		}

		if resp.StatusCode >= 500 {
			c.breaker.RecordFailure()
			lastErr = fmt.Errorf("upstream server error: status %d", resp.StatusCode)
			if attempt < c.maxRetries {
				if err := sleepWithBackoff(ctx, c.baseBackoff, attempt); err != nil {
					return nil, resp.StatusCode, err
				}
				continue
			}
			return nil, resp.StatusCode, lastErr
		}
		if resp.StatusCode < 200 || resp.StatusCode >= 300 {
			return body, resp.StatusCode, fmt.Errorf("unexpected status %d", resp.StatusCode)
		}
		c.rateLimiter.RecordSuccess()
		c.breaker.RecordSuccess()
		return body, resp.StatusCode, nil
	}
	return nil, 0, lastErr
}

// endpointWeight approximates relative public API cost. Per-exchange request
// limits remain the primary safety boundary; heavier bulk/discovery endpoints
// consume more tokens to avoid starving market-data polling.
func endpointWeight(rawURL string) float64 {
	u, _ := url.Parse(rawURL)
	path := strings.ToLower(u.Path)
	query := strings.ToLower(u.RawQuery)
	switch {
	case strings.Contains(path, "exchangeinfo"),
		strings.Contains(path, "instruments-info"),
		strings.Contains(path, "/public/instruments"),
		strings.Contains(path, "/contract/detail"):
		return 2
	case strings.Contains(path, "tickers") && !strings.Contains(query, "symbol=") && !strings.Contains(query, "instid="):
		return 2
	case strings.Contains(path, "collateral-info"),
		strings.Contains(path, "discount-rate-interest-free-quota"):
		return 2
	default:
		return 1
	}
}

func isJSONRateLimited(body []byte) bool {
	var value any
	if json.Unmarshal(body, &value) != nil {
		return false
	}
	var walk func(any) bool
	walk = func(v any) bool {
		switch x := v.(type) {
		case map[string]any:
			for key, item := range x {
				k := strings.ToLower(key)
				if k == "code" || k == "retcode" || k == "scode" || k == "s_code" || k == "errorcode" {
					if isRateLimitCode(fmt.Sprint(item)) {
						return true
					}
				}
				if strings.Contains(k, "msg") || strings.Contains(k, "message") || k == "error" {
					if isRateLimitMessage(fmt.Sprint(item)) {
						return true
					}
				}
				if walk(item) {
					return true
				}
			}
		case []any:
			for _, item := range x {
				if walk(item) {
					return true
				}
			}
		case string:
			return isRateLimitMessage(x)
		}
		return false
	}
	return walk(value)
}

func isRateLimitCode(code string) bool {
	switch strings.TrimSpace(strings.Trim(code, "\"")) {
	case "429", "10006", "10018", "10429", "50011", "50040", "50061":
		return true
	default:
		return false
	}
}

func isRateLimitMessage(message string) bool {
	m := strings.ToLower(message)
	for _, token := range []string{"too many requests", "rate limit", "rate-limit", "frequency limit", "request frequency", "requests too frequent"} {
		if strings.Contains(m, token) {
			return true
		}
	}
	return false
}

func parseRetryAfter(header http.Header, now time.Time) time.Duration {
	var retry time.Duration
	if raw := strings.TrimSpace(header.Get("Retry-After")); raw != "" {
		if seconds, err := strconv.ParseFloat(raw, 64); err == nil && seconds > 0 {
			retry = time.Duration(seconds * float64(time.Second))
		} else if at, err := http.ParseTime(raw); err == nil && at.After(now) {
			retry = at.Sub(now)
		}
	}
	for _, key := range []string{"X-Bapi-Limit-Reset-Timestamp", "X-RateLimit-Reset"} {
		raw := strings.TrimSpace(header.Get(key))
		if raw == "" {
			continue
		}
		if value, err := strconv.ParseInt(raw, 10, 64); err == nil {
			var at time.Time
			if value > 1_000_000_000_000 {
				at = time.UnixMilli(value)
			} else {
				at = time.Unix(value, 0)
			}
			if at.After(now) && at.Sub(now) > retry {
				retry = at.Sub(now)
			}
		}
	}
	return retry
}

func sleepWithBackoff(ctx context.Context, base time.Duration, attempt int) error {
	mult := 1 << minInt(attempt, 6)
	backoff := base * time.Duration(mult)
	if backoff > 30*time.Second {
		backoff = 30 * time.Second
	}
	jitter := time.Duration(rand.Int63n(int64(backoff/2) + 1))
	timer := time.NewTimer(backoff/2 + jitter)
	select {
	case <-ctx.Done():
		timer.Stop()
		return ctx.Err()
	case <-timer.C:
		return nil
	}
}

func minInt(a, b int) int {
	if a < b { return a }
	return b
}

// PollingInterval implements NFR-1 dynamic funding rate polling schedule.
func PollingInterval(now time.Time, nextSettlementMs int64, cfg domain.PollingConfig) time.Duration {
	normalSec := cfg.FundingIntervalSec
	if normalSec <= 0 { normalSec = 30 }
	fastSec := cfg.FundingFastIntervalSec
	if fastSec <= 0 { fastSec = 5 }
	if nextSettlementMs > 0 && nextSettlementMs > now.UnixMilli() {
		rem := time.Duration(nextSettlementMs-now.UnixMilli()) * time.Millisecond
		if rem <= 2*time.Minute { return time.Duration(fastSec) * time.Second }
	}
	return time.Duration(normalSec) * time.Second
}
