package resilience

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"sync"
	"sync/atomic"
	"strconv"
	"testing"
	"time"

	"nafaz_arb/internal/domain"
)

func TestRateLimiter(t *testing.T) {
	rl := NewRateLimiter(20)
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	for i := 0; i < 25; i++ {
		if err := rl.Wait(ctx); err != nil { t.Fatalf("unexpected wait error at %d: %v", i, err) }
	}
}

func TestWeightedRateLimiterHonorsBurst(t *testing.T) {
	rl := NewRateLimiterWithBurst(20, 2)
	if !rl.AllowWeight(2) { t.Fatal("expected initial weighted burst") }
	if rl.AllowWeight(1) { t.Fatal("expected burst tokens to be exhausted") }
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Millisecond)
	defer cancel()
	if err := rl.Wait(ctx, 2); !errors.Is(err, context.DeadlineExceeded) { t.Fatalf("expected weighted wait to honor context, got %v", err) }
}

func TestRateLimiterCooldownAndPenaltyRecovery(t *testing.T) {
	rl := NewRateLimiterWithBurst(10, 2)
	rl.RecordRateLimit(40 * time.Millisecond)
	if rl.Allow() { t.Fatal("request passed during rate-limit cooldown") }
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	if err := rl.Wait(ctx); err != nil { t.Fatal(err) }
	rl.mu.Lock()
	if rl.rps >= rl.baseRPS { t.Fatal("expected adaptive rate reduction") }
	rl.mu.Unlock()
	for i := 0; i < 20; i++ { rl.RecordSuccess() }
	rl.mu.Lock()
	defer rl.mu.Unlock()
	if rl.rps <= 0 { t.Fatal("effective rate must remain positive") }
}

func TestCircuitBreakerTransitions(t *testing.T) {
	cb := NewCircuitBreaker(3, 40*time.Millisecond)
	if cb.State() != StateClosed { t.Fatalf("expected CLOSED, got %s", cb.State()) }
	cb.RecordFailure(); cb.RecordFailure()
	if cb.State() != StateClosed { t.Fatalf("expected CLOSED after 2 failures, got %s", cb.State()) }
	cb.RecordFailure()
	if cb.State() != StateOpen { t.Fatalf("expected OPEN after 3 failures, got %s", cb.State()) }
	if err := cb.Allow(); !errors.Is(err, ErrCircuitOpen) { t.Fatalf("expected ErrCircuitOpen, got %v", err) }
	time.Sleep(50 * time.Millisecond)
	if cb.State() != StateHalfOpen { t.Fatalf("expected HALF_OPEN after cooldown, got %s", cb.State()) }
	if err := cb.Allow(); err != nil { t.Fatalf("expected nil on HALF_OPEN allow, got %v", err) }
	cb.RecordSuccess()
	if cb.State() != StateClosed { t.Fatalf("expected CLOSED after success, got %s", cb.State()) }
}

func TestClientRetryOnHTTP429(t *testing.T) {
	var attempts atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if attempts.Add(1) <= 1 { w.Header().Set("Retry-After", "0.03"); w.WriteHeader(http.StatusTooManyRequests); _, _ = w.Write([]byte(`{"msg":"rate limit"}`)); return }
		w.WriteHeader(http.StatusOK); _, _ = w.Write([]byte(`{"ok":true}`))
	}))
	defer srv.Close()
	client := NewClient(ClientConfig{RateLimitRPS:100, RateLimitBurst:2, MaxConcurrentRequests:2, MaxRetries:2, BaseBackoff:time.Millisecond, CircuitBreakerThreshold:5, CircuitBreakerCooldown:time.Second})
	body, code, err := client.GetJSON(context.Background(), srv.URL)
	if err != nil { t.Fatalf("expected success after retry, got %v", err) }
	if code != http.StatusOK || string(body) != `{"ok":true}` { t.Fatalf("unexpected response %d %s", code, body) }
	if client.HTTP429Count() != 1 { t.Fatalf("expected one rate-limit response, got %d", client.HTTP429Count()) }
}

func TestClientDetectsJSONRateLimitCode(t *testing.T) {
	for _, body := range []string{`{"retCode":10006,"retMsg":"Too many visits"}`, `{"code":"50011","msg":"Rate limit reached"}`, `{"code":429}`} {
		if !isJSONRateLimited([]byte(body)) { t.Errorf("expected rate limit detection for %s", body) }
	}
	if isJSONRateLimited([]byte(`{"code":"0","msg":"success"}`)) { t.Fatal("false positive on success payload") }
}

func TestClientRetriesHTTP200RateLimitPayload(t *testing.T) {
	var attempts atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if attempts.Add(1) == 1 { _, _ = w.Write([]byte(`{"code":"50011","msg":"Rate limit reached"}`)); return }
		_, _ = w.Write([]byte(`{"code":"0","data":[]}`))
	}))
	defer srv.Close()
	client := NewClient(ClientConfig{RateLimitRPS:100, RateLimitBurst:2, MaxConcurrentRequests:2, MaxRetries:2, BaseBackoff:time.Millisecond, CircuitBreakerThreshold:5, CircuitBreakerCooldown:time.Second})
	_, code, err := client.GetJSON(context.Background(), srv.URL)
	if err != nil || code != http.StatusOK { t.Fatalf("expected retry success, status=%d err=%v", code, err) }
	if attempts.Load() != 2 || client.HTTP429Count() != 1 { t.Fatalf("expected one retry, attempts=%d limits=%d", attempts.Load(), client.HTTP429Count()) }
}

func TestClientEnforcesMaxConcurrency(t *testing.T) {
	var active, peak atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		n := active.Add(1)
		for { old := peak.Load(); if n <= old || peak.CompareAndSwap(old,n) { break } }
		time.Sleep(30*time.Millisecond)
		active.Add(-1)
		_, _ = w.Write([]byte(`{"ok":true}`))
	}))
	defer srv.Close()
	client := NewClient(ClientConfig{RateLimitRPS:100, RateLimitBurst:10, MaxConcurrentRequests:2, MaxRetries:0})
	var wg sync.WaitGroup
	for i:=0;i<8;i++ { wg.Add(1); go func(){ defer wg.Done(); if _,_,err:=client.GetJSON(context.Background(),srv.URL); err!=nil { t.Error(err) } }() }
	wg.Wait()
	if peak.Load() > 2 { t.Fatalf("max concurrency exceeded: %d", peak.Load()) }
}

func TestEndpointWeight(t *testing.T) {
	cases := map[string]float64{
		"https://api.test/v5/market/orderbook?symbol=BTCUSDT": 1,
		"https://api.test/v5/market/instruments-info?category=linear": 2,
		"https://api.test/v5/market/tickers?category=linear": 2,
		"https://api.test/v5/market/tickers?category=linear&symbol=BTCUSDT": 1,
	}
	for raw, want := range cases { if got:=endpointWeight(raw); got!=want { t.Errorf("endpointWeight(%s)=%v want %v",raw,got,want) } }
}

func TestParseRetryAfter(t *testing.T) {
	now := time.Unix(1_700_000_000, 0)
	h := make(http.Header)
	h.Set("Retry-After", "2.5")
	if got := parseRetryAfter(h, now); got != 2500*time.Millisecond {
		t.Fatalf("Retry-After parsed as %v, want 2.5s", got)
	}
	h = make(http.Header)
	h.Set("X-Bapi-Limit-Reset-Timestamp", strconv.FormatInt(now.Add(3*time.Second).UnixMilli(), 10))
	if got := parseRetryAfter(h, now); got != 3*time.Second {
		t.Fatalf("Bybit reset parsed as %v, want 3s", got)
	}
}

func TestPollingInterval(t *testing.T) {
	cfg := domain.PollingConfig{FundingIntervalSec:30, FundingFastIntervalSec:5}
	now := time.UnixMilli(1_700_000_000_000)
	if d:=PollingInterval(now,now.Add(10*time.Minute).UnixMilli(),cfg); d!=30*time.Second { t.Fatalf("expected 30s, got %v",d) }
	if d:=PollingInterval(now,now.Add(90*time.Second).UnixMilli(),cfg); d!=5*time.Second { t.Fatalf("expected 5s, got %v",d) }
}


func TestRateLimitWaitDoesNotHoldConcurrencySlot(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte(`{"ok":true}`))
	}))
	defer srv.Close()
	client := NewClient(ClientConfig{RateLimitRPS:0.1, RateLimitBurst:1, MaxConcurrentRequests:1, MaxRetries:0})
	if !client.rateLimiter.Allow() {
		t.Fatal("expected to consume initial rate-limit token")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
	defer cancel()
	done := make(chan struct{})
	go func() {
		defer close(done)
		_, _, _ = client.GetJSON(ctx, srv.URL)
	}()
	deadline := time.Now().Add(30*time.Millisecond)
	for time.Now().Before(deadline) {
		if len(client.concurrency) != 0 {
			t.Fatalf("rate-limited request occupied concurrency slot while waiting")
		}
		time.Sleep(time.Millisecond)
	}
	<-done
}
