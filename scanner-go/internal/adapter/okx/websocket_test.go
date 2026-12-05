package okx

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/coder/websocket"
	"nafaz_arb/internal/adapter"
	"nafaz_arb/internal/domain"
)

func TestParseBooks5SnapshotUsesReceiveTimeAndDiscoveredMarketMetadata(t *testing.T) {
	received := time.UnixMilli(1_700_000_000_250)
	desc := domain.MarketDescriptor{
		Exchange: "okx", RawSymbol: "BTC-USDT-SWAP", CanonSymbol: "BTC/USDT:USDT",
		BaseAsset: "BTC", QuoteAsset: "USDT", MarketType: domain.MarketTypeLinearPerp,
		ContractMultiplier: 0.01, Volume24hUSDT: 12_000_000, Active: true,
	}
	frame := []byte(`{"arg":{"channel":"books5","instId":"BTC-USDT-SWAP"},"data":[{"asks":[["101","2","2","1"]],"bids":[["100","3","3","1"]],"ts":"1700000000000"}]}`)

	book, ok, err := parseBooks5Snapshot(frame, map[string]domain.MarketDescriptor{desc.RawSymbol: desc}, received)
	if err != nil {
		t.Fatalf("parseBooks5Snapshot() error = %v", err)
	}
	if !ok {
		t.Fatal("expected a subscribed books5 snapshot")
	}
	if book.TimestampMs != received.UnixMilli() {
		t.Fatalf("received timestamp = %d, want %d", book.TimestampMs, received.UnixMilli())
	}
	if book.ExchangeTimestampMs != 1_700_000_000_000 {
		t.Fatalf("exchange timestamp = %d", book.ExchangeTimestampMs)
	}
	if book.Volume24hUSDT != 12_000_000 || book.Bids[0].Quantity != 0.03 || book.Asks[0].Quantity != 0.02 {
		t.Fatalf("book metadata/depth not normalized: %+v", book)
	}
}

func TestParseBooks5SnapshotIgnoresControlMessagesAndOtherChannels(t *testing.T) {
	desc := domain.MarketDescriptor{Exchange: "okx", RawSymbol: "BTC-USDT", CanonSymbol: "BTC/USDT", BaseAsset: "BTC", QuoteAsset: "USDT", MarketType: domain.MarketTypeSpot, Active: true}
	for _, frame := range [][]byte{
		[]byte("pong"),
		[]byte(`{"event":"subscribe","arg":{"channel":"books5","instId":"BTC-USDT"}}`),
		[]byte(`{"arg":{"channel":"bbo-tbt","instId":"BTC-USDT"},"data":[]}`),
	} {
		if _, ok, err := parseBooks5Snapshot(frame, map[string]domain.MarketDescriptor{desc.RawSymbol: desc}, time.UnixMilli(1_700_000_000_000)); err != nil || ok {
			t.Fatalf("control/unsubscribed frame should be ignored, ok=%v err=%v", ok, err)
		}
	}
	if _, ok, err := parseBooks5Snapshot([]byte(`{"event":"error","code":"60012","msg":"Invalid request"}`), nil, time.Now()); err == nil || ok {
		t.Fatalf("subscription error should be surfaced, ok=%v err=%v", ok, err)
	}
}

func TestStreamOrderBooksSubscribesAndPublishesSnapshots(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		conn, err := websocket.Accept(w, r, nil)
		if err != nil {
			return
		}
		defer conn.Close(websocket.StatusNormalClosure, "test complete")
		_, request, err := conn.Read(r.Context())
		if err != nil {
			return
		}
		var sub struct {
			Op   string `json:"op"`
			Args []struct {
				Channel string `json:"channel"`
				InstID  string `json:"instId"`
			} `json:"args"`
		}
		if json.Unmarshal(request, &sub) != nil || sub.Op != "subscribe" || len(sub.Args) != 1 || sub.Args[0].Channel != "books5" || sub.Args[0].InstID != "BTC-USDT" {
			return
		}
		_ = conn.Write(r.Context(), websocket.MessageText, []byte(`{"event":"subscribe","arg":{"channel":"books5","instId":"BTC-USDT"}}`))
		_ = conn.Write(r.Context(), websocket.MessageText, []byte(`{"arg":{"channel":"books5","instId":"BTC-USDT"},"data":[{"asks":[["101","2","2","1"]],"bids":[["100","3","3","1"]],"ts":"1700000000000"}]}`))
		<-r.Context().Done()
	}))
	defer server.Close()

	cfg := domain.ExchangeConfig{BaseURL: "https://www.okx.com", WSURL: "ws" + strings.TrimPrefix(server.URL, "http")}
	created, err := NewAdapter(cfg)
	if err != nil {
		t.Fatal(err)
	}
	streamer, ok := created.(adapter.OrderBookStreamer)
	if !ok {
		t.Fatal("OKX adapter must implement OrderBookStreamer")
	}
	market := domain.MarketDescriptor{Exchange: "okx", RawSymbol: "BTC-USDT", CanonSymbol: "BTC/USDT", BaseAsset: "BTC", QuoteAsset: "USDT", MarketType: domain.MarketTypeSpot, Active: true, Volume24hUSDT: 1_000_000}
	ctx, cancel := context.WithCancel(context.Background())
	events := streamer.StreamOrderBooks(ctx, []domain.MarketDescriptor{market})
	defer cancel()
	select {
	case event := <-events:
		if event.Err != nil {
			t.Fatalf("stream event error: %v", event.Err)
		}
		if event.Snapshot == nil || event.Snapshot.CanonSymbol != market.CanonSymbol || event.Snapshot.Volume24hUSDT != market.Volume24hUSDT {
			t.Fatalf("unexpected snapshot: %+v", event.Snapshot)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("timed out waiting for streamed orderbook snapshot")
	}
}

func TestStreamOrderBooksResetsReconnectBackoffAfterReceivingSnapshot(t *testing.T) {
	attempts := 0
	fourthConnection := make(chan struct{}, 1)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		attempts++
		attempt := attempts
		conn, err := websocket.Accept(w, r, nil)
		if err != nil {
			return
		}
		defer conn.Close(websocket.StatusNormalClosure, "test complete")

		if attempt == 4 {
			fourthConnection <- struct{}{}
			<-r.Context().Done()
			return
		}
		if attempt < 3 {
			return
		}

		_, _, err = conn.Read(r.Context())
		if err != nil {
			return
		}
		_ = conn.Write(r.Context(), websocket.MessageText, []byte(`{"event":"subscribe","arg":{"channel":"books5","instId":"BTC-USDT"}}`))
		_ = conn.Write(r.Context(), websocket.MessageText, []byte(`{"arg":{"channel":"books5","instId":"BTC-USDT"},"data":[{"asks":[["101","2","2","1"]],"bids":[["100","3","3","1"]],"ts":"1700000000000"}]}`))
	}))
	defer server.Close()

	created, err := NewAdapter(domain.ExchangeConfig{BaseURL: "https://www.okx.com", WSURL: "ws" + strings.TrimPrefix(server.URL, "http")})
	if err != nil {
		t.Fatal(err)
	}
	streamer := created.(adapter.OrderBookStreamer)
	market := domain.MarketDescriptor{Exchange: "okx", RawSymbol: "BTC-USDT", CanonSymbol: "BTC/USDT", BaseAsset: "BTC", QuoteAsset: "USDT", MarketType: domain.MarketTypeSpot, Active: true, Volume24hUSDT: 1_000_000}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	events := streamer.StreamOrderBooks(ctx, []domain.MarketDescriptor{market})

	deadline := time.After(8 * time.Second)
	snapshotSeen := false
	for !snapshotSeen {
		select {
		case event, ok := <-events:
			if !ok {
				t.Fatal("stream closed before a snapshot was received")
			}
			if event.Err != nil {
				continue
			}
			snapshotSeen = event.Snapshot != nil
		case <-deadline:
			t.Fatal("timed out waiting for the post-failure snapshot")
		}
	}

	select {
	case <-fourthConnection:
	case <-time.After(3 * time.Second):
		t.Fatal("reconnect backoff was not reset after the stream delivered a snapshot")
	}
}
