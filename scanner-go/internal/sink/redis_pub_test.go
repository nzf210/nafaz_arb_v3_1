package sink

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"os"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"nafaz_arb/internal/domain"
)

func makeTestSignal(dedupKey string, netYield float64, nowMs int64) domain.SignalPayload {
	return domain.SignalPayload{
		SchemaVersion:      domain.SchemaVersionV31,
		SignalID:           "sig_test_1",
		DedupKey:           dedupKey,
		ProfileID:          "funding_carry_core",
		RouteType:          domain.RoutePerpPerpCrossCEX,
		BaseAsset:          "BTC",
		TargetNotionalUSDT: 1000,
		Legs: domain.SignalLegs{
			LegA: domain.SignalLeg{
				Exchange:      "okx",
				MarketType:    domain.MarketTypeLinearPerp,
				RawSymbol:     "BTC-USDT-SWAP",
				CanonSymbol:   "BTC/USDT:USDT",
				Action:        domain.ActionBuyLong,
				VWAPPrice:     65000,
				FundingRate:   -0.0001,
				IntervalHours: 8,
			},
			LegB: domain.SignalLeg{
				Exchange:      "bybit",
				MarketType:    domain.MarketTypeLinearPerp,
				RawSymbol:     "BTCUSDT",
				CanonSymbol:   "BTC/USDT:USDT",
				Action:        domain.ActionSellShort,
				VWAPPrice:     65010,
				FundingRate:   0.0005,
				IntervalHours: 8,
			},
		},
		Metrics: domain.SignalMetrics{
			GrossFunding24h: 0.0018,
			RoundTripCost:   0.0012,
			NetDailyYield:   netYield,
			BreakevenDays:   0.67,
		},
		GeneratedAtMs: nowMs,
		ExpiresAtMs:   nowMs + 2500,
	}
}

func TestSignalPublisher_DeduplicationAndCooldown(t *testing.T) {
	ctx := context.Background()
	mem := NewMemoryKVStore()
	fakeNow := time.Unix(1_700_000_000, 0)
	mem.SetClock(func() time.Time { return fakeNow })

	pub := NewSignalPublisher(mem, domain.EngineConfig{
		DedupCooldownSec: 300,
		MinYieldDelta:    0.0005, // 0.05% daily yield jump threshold
	})

	dedupKey := "perp_perp_cross_cex:BTC:okx:bybit"

	// 1. First signal publishes
	sig1 := makeTestSignal(dedupKey, 0.0020, fakeNow.UnixMilli())
	ok, err := pub.PublishSignal(ctx, sig1)
	if err != nil || !ok {
		t.Fatalf("expected first signal to publish, ok=%v err=%v", ok, err)
	}

	// 2. Identical signal during cooldown is suppressed
	fakeNow = fakeNow.Add(10 * time.Second)
	sig2 := makeTestSignal(dedupKey, 0.0020, fakeNow.UnixMilli())
	ok, err = pub.PublishSignal(ctx, sig2)
	if err != nil || ok {
		t.Fatalf("expected duplicate signal to be suppressed during cooldown, ok=%v err=%v", ok, err)
	}

	// 3. Small yield increase (< MinYieldDelta 0.0005) is still suppressed
	fakeNow = fakeNow.Add(10 * time.Second)
	sig3 := makeTestSignal(dedupKey, 0.0023, fakeNow.UnixMilli())
	ok, err = pub.PublishSignal(ctx, sig3)
	if err != nil || ok {
		t.Fatalf("expected small yield delta signal to be suppressed, ok=%v err=%v", ok, err)
	}

	// 4. Yield spike >= MinYieldDelta (0.0020 -> 0.0026, delta = 0.0006 >= 0.0005) bypasses cooldown
	fakeNow = fakeNow.Add(10 * time.Second)
	sig4 := makeTestSignal(dedupKey, 0.0026, fakeNow.UnixMilli())
	ok, err = pub.PublishSignal(ctx, sig4)
	if err != nil || !ok {
		t.Fatalf("expected yield spike signal to publish immediately, ok=%v err=%v", ok, err)
	}

	// 5. After TTL cooldown expires (> 300s), lower yield signal can publish again
	fakeNow = fakeNow.Add(301 * time.Second)
	sig5 := makeTestSignal(dedupKey, 0.0018, fakeNow.UnixMilli())
	ok, err = pub.PublishSignal(ctx, sig5)
	if err != nil || !ok {
		t.Fatalf("expected signal after cooldown expiration to publish, ok=%v err=%v", ok, err)
	}

	msgs := mem.PublishedMessages(domain.KeyCoreSignals)
	if len(msgs) != 3 {
		t.Fatalf("expected 3 published JSON messages in %s, got %d", domain.KeyCoreSignals, len(msgs))
	}

	var decoded domain.SignalPayload
	if err := json.Unmarshal([]byte(msgs[0]), &decoded); err != nil {
		t.Fatalf("failed to unmarshal published signal JSON: %v", err)
	}
	if decoded.SchemaVersion != domain.SchemaVersionV31 || decoded.DedupKey != dedupKey {
		t.Fatalf("unexpected decoded payload: %+v", decoded)
	}
}

func TestSignalPublisher_MetaObservabilityHelpers(t *testing.T) {
	ctx := context.Background()
	mem := NewMemoryKVStore()
	pub := NewSignalPublisher(mem, domain.EngineConfig{
		DedupCooldownSec: 300,
		MinYieldDelta:    0.0005,
	})

	if err := pub.UpdateExchangeHealth(ctx, "okx", "healthy", 1700000000123, 42, 0); err != nil {
		t.Fatalf("UpdateExchangeHealth failed: %v", err)
	}
	exHash := mem.GetHash(domain.KeyPrefixMetaExchange + "okx")
	if exHash["status"] != "healthy" || exHash["active_symbols_count"] != "42" {
		t.Fatalf("unexpected exchange health hash: %v", exHash)
	}

	if err := pub.UpdateCollateralSnapshot(ctx, &domain.CollateralSnapshot{
		Exchange:    "okx",
		AssetRatios: map[string]float64{"BTC": 0.95, "ETH": 0.90},
		TimestampMs: 1700000000500,
	}); err != nil {
		t.Fatalf("UpdateCollateralSnapshot failed: %v", err)
	}
	colHash := mem.GetHash(domain.KeyPrefixMetaCollateral + "okx")
	if colHash["BTC"] != "0.9500" || colHash["ETH"] != "0.9000" {
		t.Fatalf("unexpected collateral hash: %v", colHash)
	}

	if err := pub.RecordRejectionStats(ctx, map[string]int64{
		"stale_book":    3,
		"low_net_yield": 5,
	}); err != nil {
		t.Fatalf("RecordRejectionStats failed: %v", err)
	}
	if err := pub.RecordRejectionStats(ctx, map[string]int64{
		"stale_book": 2,
	}); err != nil {
		t.Fatalf("RecordRejectionStats second call failed: %v", err)
	}
	rejHash := mem.GetHash(domain.KeyMetaRejectionStats)
	if rejHash["stale_book"] != "5" || rejHash["low_net_yield"] != "5" {
		t.Fatalf("unexpected rejection stats hash: %v", rejHash)
	}
}

func TestMemoryKVStoreSetNXTTLIsAtomicAndExpires(t *testing.T) {
	mem := NewMemoryKVStore()
	fakeNow := time.Unix(1_700_000_000, 0)
	mem.SetClock(func() time.Time { return fakeNow })
	const workers = 64
	var wg sync.WaitGroup
	var mu sync.Mutex
	wins := 0
	for i := 0; i < workers; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			ok, err := mem.SetNXTTL(context.Background(), "candidate:one", "payload", time.Minute)
			if err != nil { t.Errorf("SetNXTTL: %v", err); return }
			if ok { mu.Lock(); wins++; mu.Unlock() }
		}()
	}
	wg.Wait()
	if wins != 1 { t.Fatalf("expected exactly one atomic winner, got %d", wins) }
	fakeNow = fakeNow.Add(61 * time.Second)
	ok, err := mem.SetNXTTL(context.Background(), "candidate:one", "payload-2", time.Minute)
	if err != nil || !ok { t.Fatalf("expired key should be claimable again, ok=%v err=%v", ok, err) }
}

func TestRESPClientSetNXTTLIntegration(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" { t.Skip("TEST_REDIS_ADDR is not configured") }
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	client := NewRESPClient(addr, 2*time.Second)
	key := fmt.Sprintf("test:directional:setnx:%d", time.Now().UnixNano())
	defer client.Del(context.Background(), key)

	const workers = 32
	var wg sync.WaitGroup
	var mu sync.Mutex
	wins := 0
	for i := 0; i < workers; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			ok, err := client.SetNXTTL(ctx, key, "claimed", time.Minute)
			if err != nil { t.Errorf("Redis SET NX PX failed: %v", err); return }
			if ok { mu.Lock(); wins++; mu.Unlock() }
		}()
	}
	wg.Wait()
	if wins != 1 { t.Fatalf("Redis atomic claim expected one winner, got %d", wins) }
	value, err := client.Get(ctx, key)
	if err != nil || value != "claimed" { t.Fatalf("Redis candidate key mismatch value=%q err=%v", value, err) }
}

func readTestRESPCommand(reader *bufio.Reader) ([]string, error) {
	line, err := reader.ReadString('\n')
	if err != nil { return nil, err }
	line = strings.TrimSpace(line)
	if len(line) < 2 || line[0] != '*' { return nil, fmt.Errorf("invalid RESP array header: %q", line) }
	count, err := strconv.Atoi(line[1:])
	if err != nil { return nil, err }
	args := make([]string, count)
	for i := range args {
		header, err := reader.ReadString('\n')
		if err != nil { return nil, err }
		header = strings.TrimSpace(header)
		if len(header) < 2 || header[0] != '$' { return nil, fmt.Errorf("invalid RESP bulk header: %q", header) }
		size, err := strconv.Atoi(header[1:])
		if err != nil { return nil, err }
		buf := make([]byte, size+2)
		if _, err := io.ReadFull(reader, buf); err != nil { return nil, err }
		args[i] = string(buf[:size])
	}
	return args, nil
}

func TestRESPClientAuthenticatesBeforeCommand(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil { t.Fatal(err) }
	defer listener.Close()
	serverErr := make(chan error, 1)
	go func() {
		conn, err := listener.Accept()
		if err != nil { serverErr <- err; return }
		defer conn.Close()
		reader := bufio.NewReader(conn)
		auth, err := readTestRESPCommand(reader)
		if err != nil { serverErr <- err; return }
		if strings.Join(auth, "|") != "AUTH|scanner-user|scanner-secret" {
			serverErr <- fmt.Errorf("unexpected AUTH command: %#v", auth); return
		}
		if _, err := io.WriteString(conn, "+OK\r\n"); err != nil { serverErr <- err; return }
		command, err := readTestRESPCommand(reader)
		if err != nil { serverErr <- err; return }
		if strings.Join(command, "|") != "GET|health" {
			serverErr <- fmt.Errorf("unexpected Redis command: %#v", command); return
		}
		_, err = io.WriteString(conn, "$5\r\nready\r\n")
		serverErr <- err
	}()
	client := NewRESPClientWithOptions(RESPClientOptions{
		Addr: listener.Addr().String(), Timeout: time.Second,
		Username: "scanner-user", Password: "scanner-secret",
	})
	value, err := client.Get(context.Background(), "health")
	if err != nil || value != "ready" { t.Fatalf("authenticated GET value=%q err=%v", value, err) }
	if err := <-serverErr; err != nil { t.Fatal(err) }
}

func TestRESPClientPoolReusesConnections(t *testing.T) {
	var acceptCount int32
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil { t.Fatal(err) }
	defer listener.Close()
	done := make(chan error, 1)
	go func() {
		for {
			conn, err := listener.Accept()
			if err != nil { done <- err; return }
			atomic.AddInt32(&acceptCount, 1)
			go func() {
				defer conn.Close()
				reader := bufio.NewReader(conn)
				for {
					command, err := readTestRESPCommand(reader)
					if err != nil { return }
					if strings.Join(command, "|") != "GET|health" {
						done <- fmt.Errorf("unexpected command: %#v", command)
						return
					}
					if _, err := io.WriteString(conn, "$5\r\nready\r\n"); err != nil { return }
				}
			}()
		}
	}()
	client := NewRESPClientWithOptions(RESPClientOptions{
		Addr: listener.Addr().String(), Timeout: time.Second, PoolSize: 2,
	})
	for i := 0; i < 5; i++ {
		value, err := client.Get(context.Background(), "health")
		if err != nil || value != "ready" { t.Fatalf("GET #%d value=%q err=%v", i, value, err) }
	}
	if conns := atomic.LoadInt32(&acceptCount); conns != 1 {
		t.Fatalf("expected 1 pooled connection after 5 sequential GETs, got %d", conns)
	}
	listener.Close() // unblocks the accept loop
	// Give the server goroutine a moment to drain before checking done.
	// The pooled connection stays open, so the accept loop exits via Close.
	select {
	case err := <-done:
		if err != nil && !strings.Contains(err.Error(), "use of closed network connection") { t.Fatal(err) }
	case <-time.After(100 * time.Millisecond):
	}
}
