package adapter_test

import (
	"context"
	"net/http"
	"net/http/httptest"
	"reflect"
	"sync/atomic"
	"testing"

	"nafaz_arb/internal/adapter"
	"nafaz_arb/internal/adapter/bybit"
	"nafaz_arb/internal/adapter/mexc"
	"nafaz_arb/internal/adapter/okx"
	"nafaz_arb/internal/domain"
)

func TestRegistryAndAdapterContracts(t *testing.T) {
	reg := adapter.NewRegistry()
	reg.Register("okx", okx.NewAdapter)
	reg.Register("bybit", bybit.NewAdapter)
	reg.Register("mexc", mexc.NewAdapter)

	wantNames := []string{"bybit", "mexc", "okx"}
	if !reflect.DeepEqual(reg.Names(), wantNames) {
		t.Fatalf("Names() = %v, want %v", reg.Names(), wantNames)
	}

	if _, err := reg.Create("unknown", domain.ExchangeConfig{}); err == nil {
		t.Fatalf("expected error for unregistered exchange")
	}

	for _, name := range wantNames {
		verifySingleAdapterContract(t, reg, name)
	}
}

func newContractTestServer(attempts *atomic.Int32) *httptest.Server {
	return httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if attempts.Add(1) == 1 {
			w.WriteHeader(http.StatusTooManyRequests)
			return
		}
		switch r.URL.Path {
		case "/api/v5/market/candles":
			_, _ = w.Write([]byte(`{"code":"0","data":[["1700000000000","60000","60100","59900","60050","12","12","720000","1"]]}`))
		case "/v5/market/kline":
			_, _ = w.Write([]byte(`{"retCode":0,"result":{"list":[["1700000000000","60000","60100","59900","60050","12","720000"]]}}`))
		case "/api/v3/klines":
			_, _ = w.Write([]byte(`[["1700000000000","60000","60100","59900","60050","12","1700000001000","720000","1","1","1","0"]]`))
		case "/api/v1/contract/kline/BTC_USDT":
			_, _ = w.Write([]byte(`{"success":true,"data":{"time":[1700000000],"open":[60000],"high":[60100],"low":[59900],"close":[60050],"vol":[12]}}`))
		default:
			_, _ = w.Write([]byte(`{
				"bids": [{"price": 60000, "quantity": 1.5}],
				"asks": [{"price": 60010, "quantity": 1.5}],
				"volume_24h_usdt": 10000000,
				"funding_rate": 0.0004,
				"interval_hours": 8,
				"next_settlement_ms": 1700028800000,
				"timestamp_ms": 1700000000000,
				"asset_ratios": {"USDT": 1.0, "BTC": 0.95}
			}`))
		}
	}))
}

func verifySingleAdapterContract(t *testing.T, reg *adapter.Registry, name string) {
	t.Helper()
	var attempts atomic.Int32
	srv := newContractTestServer(&attempts)
	defer srv.Close()

	ad, err := reg.Create(name, domain.ExchangeConfig{
		Enabled:       true,
		BaseURL:       srv.URL,
		RateLimitRPS:  50,
		MaxRetries:    2,
		UnifiedMargin: true,
	})
	if err != nil {
		t.Fatalf("Create(%q) failed: %v", name, err)
	}
	if ad.Name() != name {
		t.Fatalf("Name() = %q, want %q", ad.Name(), name)
	}

	verifyAdapterSymbolRoundtrip(t, ad, name)
	verifyAdapterEndpoints(t, ad, name)
}

func verifyAdapterSymbolRoundtrip(t *testing.T, ad adapter.ExchangeAdapter, name string) {
	t.Helper()
	for _, base := range []string{"BTC", "ETH", "SOL"} {
		for _, mt := range []domain.MarketType{domain.MarketTypeSpot, domain.MarketTypeLinearPerp} {
			canon, err := domain.NewCanonSymbol(base, mt)
			if err != nil {
				t.Fatal(err)
			}
			raw := ad.ToRawSymbol(canon)
			if raw == "" {
				t.Fatalf("%s: empty raw symbol for %s", name, canon)
			}
			roundtrip, err := ad.NormalizeSymbol(raw, mt)
			if err != nil || roundtrip != canon {
				t.Fatalf("%s: roundtrip %q -> %q (err=%v) != %q", name, raw, roundtrip, err, canon)
			}
		}
	}
}

func verifyAdapterEndpoints(t *testing.T, ad adapter.ExchangeAdapter, name string) {
	t.Helper()
	ob, err := ad.FetchOrderBook(context.Background(), "BTC/USDT:USDT")
	if err != nil || ob.Exchange != name || len(ob.Bids) == 0 {
		t.Fatalf("%s invalid orderbook: %+v err=%v", name, ob, err)
	}

	fr, err := ad.FetchFundingRate(context.Background(), "BTC/USDT:USDT")
	if err != nil || fr.IntervalHours <= 0 {
		t.Fatalf("%s invalid funding rate: %+v err=%v", name, fr, err)
	}

	col, err := ad.FetchCollateralRatio(context.Background())
	if err != nil || col.Exchange != name {
		t.Fatalf("%s invalid collateral: %+v err=%v", name, col, err)
	}

	markets, err := ad.FetchMarkets(context.Background())
	if err != nil || len(markets) == 0 {
		t.Fatalf("%s FetchMarkets failed: len=%d err=%v", name, len(markets), err)
	}

	for _, symbol := range []domain.CanonSymbol{"BTC/USDT", "BTC/USDT:USDT"} {
		provider, ok := ad.(adapter.OHLCVProvider)
		if !ok { t.Fatalf("%s does not implement OHLCVProvider", name) }
		candles, err := provider.FetchOHLCV(context.Background(), symbol, "1h", 20)
		if err != nil || len(candles) == 0 || candles[0].TimestampMs <= 0 {
			t.Fatalf("%s invalid OHLCV for %s: len=%d err=%v", name, symbol, len(candles), err)
		}
	}
}
