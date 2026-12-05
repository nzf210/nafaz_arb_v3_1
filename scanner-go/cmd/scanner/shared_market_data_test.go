package main

import (
	"context"
	"encoding/json"
	"testing"
	"time"

	"nafaz_arb/internal/domain"
	"nafaz_arb/internal/engine"
	"nafaz_arb/internal/sink"
)

func sharedTestDescriptor(exchange, base string, marketType domain.MarketType) domain.MarketDescriptor {
	canon, err := domain.NewCanonSymbol(base, marketType)
	if err != nil {
		panic(err)
	}
	raw := base + "-USDT"
	if marketType == domain.MarketTypeLinearPerp {
		raw += "-SWAP"
	}
	return domain.MarketDescriptor{
		Exchange: exchange, RawSymbol: raw, CanonSymbol: canon,
		BaseAsset: base, QuoteAsset: "USDT", MarketType: marketType,
		Active: true, ContractMultiplier: 1, DiscoveredAtMs: time.Now().UnixMilli(),
	}
}

func sharedTestRegistry() (*engine.MarketRegistry, []engine.ExchangeMeta) {
	registry := engine.NewMarketRegistry()
	cfg := domain.ExchangeConfig{
		MarketDiscovery: domain.MarketDiscoveryConfig{
			Enabled: true, Markets: []string{"spot", "linear_perpetual"},
			QuoteAssets: []string{"USDT"},
		},
	}
	now := time.Now().UnixMilli()
	registry.UpdateExchangeMarkets("okx", cfg, []domain.MarketDescriptor{
		sharedTestDescriptor("okx", "BTC", domain.MarketTypeSpot),
		sharedTestDescriptor("okx", "BTC", domain.MarketTypeLinearPerp),
		sharedTestDescriptor("okx", "ETH", domain.MarketTypeSpot),
		sharedTestDescriptor("okx", "ETH", domain.MarketTypeLinearPerp),
		sharedTestDescriptor("okx", "SOL", domain.MarketTypeSpot),
		sharedTestDescriptor("okx", "SOL", domain.MarketTypeLinearPerp),
	}, now)
	registry.UpdateExchangeMarkets("bybit", cfg, []domain.MarketDescriptor{
		sharedTestDescriptor("bybit", "BTC", domain.MarketTypeSpot),
	}, now)
	registry.UpdateExchangeMarkets("mexc", cfg, []domain.MarketDescriptor{
		sharedTestDescriptor("mexc", "BTC", domain.MarketTypeLinearPerp),
	}, now)
	return registry, []engine.ExchangeMeta{
		{Name: "okx", Healthy: true},
		{Name: "bybit", Healthy: true},
		{Name: "mexc", Healthy: true},
	}
}

func TestDirectionalUniverseContainsOnlyHedgeSelectedAssets(t *testing.T) {
	registry, exchanges := sharedTestRegistry()
	snapshot := buildSharedMarketRegistry(exchanges, registry, time.Now().UnixMilli())

	// BTC and ETH are selected by Hedge; SOL exists in the market registry but
	// is not selected. ETH has only one eligible venue, so it remains available
	// for direction analysis while the Python execution path still blocks entry.
	selected := hedgeSelectedSharedMarkets(snapshot, engine.MatchResult{
		MatchedBaseAssets: []string{"BTC", "ETH"},
	})
	if len(selected) != 6 {
		t.Fatalf("expected four BTC and two single-venue ETH records, got %d", len(selected))
	}
	seenETH := 0
	for _, market := range selected {
		if market.BaseAsset != "BTC" && market.BaseAsset != "ETH" {
			t.Fatalf("Directional received non-Hedge-selected asset: %+v", market)
		}
		if market.BaseAsset == "ETH" {
			seenETH++
			if market.EligibleVenueCount != 1 {
				t.Fatalf("ETH should remain a single-venue analysis asset: %+v", market)
			}
		}
	}
	if seenETH != 2 {
		t.Fatalf("expected both ETH market types to remain in the analysis universe, got %d", seenETH)
	}
}

func TestSharedMarketEligibilityIsIndependentForSpotAndFutures(t *testing.T) {
	registry, exchanges := sharedTestRegistry()
	snapshot := buildSharedMarketRegistry(exchanges, registry, time.Now().UnixMilli())
	byKey := make(map[string]sharedMarketDescriptor)
	for _, market := range snapshot.Markets {
		byKey[marketEligibilityKey(market.MarketDescriptor)] = market
	}
	spot := byKey["spot:BTC:USDT"]
	if spot.EligibleVenueCount != 2 || len(spot.EligibleExchanges) != 2 {
		t.Fatalf("BTC Spot should be eligible on exactly two CEXs: %+v", spot)
	}
	perp := byKey["linear_perp:BTC:USDT"]
	if perp.EligibleVenueCount != 2 || len(perp.EligibleExchanges) != 2 {
		t.Fatalf("BTC Futures should be eligible on exactly two CEXs: %+v", perp)
	}
	eth := byKey["spot:ETH:USDT"]
	if eth.EligibleVenueCount != 1 {
		t.Fatalf("ETH Spot must remain ineligible with one CEX: %+v", eth)
	}
	if len(eligibleSharedMarkets(snapshot)) != 4 {
		t.Fatalf("expected four BTC market descriptors across two market types, got %d", len(eligibleSharedMarkets(snapshot)))
	}
}

func TestSharedMarketPublisherWritesFreshOrderbooksAndRegistry(t *testing.T) {
	registry, exchanges := sharedTestRegistry()
	eligible := make(map[string]bool)
	for _, market := range eligibleSharedMarkets(buildSharedMarketRegistry(exchanges, registry, time.Now().UnixMilli())) {
		eligible[market.Exchange+":"+string(market.CanonSymbol)] = true
	}
	if !eligible["okx:BTC/USDT"] || !eligible["bybit:BTC/USDT"] {
		t.Fatal("eligible BTC Spot must include every eligible venue")
	}
	if eligible["okx:ETH/USDT"] {
		t.Fatal("single-venue ETH must not be published as Directional-eligible")
	}
	store := engine.NewStateStore()
	store.SetMarketRegistry(registry)
	for _, exchange := range exchanges {
		store.UpsertExchange(exchange)
	}
	now := time.Now().UnixMilli()
	store.UpdateOrderBook(&domain.OrderBookSnapshot{
		Exchange: "okx", CanonSymbol: "BTC/USDT", RawSymbol: "BTC-USDT",
		MarketType: domain.MarketTypeSpot, TimestampMs: now,
		Bids: []domain.OrderBookLevel{{Price: 100, Quantity: 2}},
		Asks: []domain.OrderBookLevel{{Price: 101, Quantity: 3}},
	})
	store.UpdateOrderBook(&domain.OrderBookSnapshot{
		Exchange: "bybit", CanonSymbol: "BTC/USDT", RawSymbol: "BTCUSDT",
		MarketType: domain.MarketTypeSpot, TimestampMs: now,
		Bids: []domain.OrderBookLevel{{Price: 99.9, Quantity: 2}},
		Asks: []domain.OrderBookLevel{{Price: 100.9, Quantity: 3}},
	})
	store.UpdateOrderBook(&domain.OrderBookSnapshot{
		Exchange: "okx", CanonSymbol: "ETH/USDT", RawSymbol: "ETH-USDT",
		MarketType: domain.MarketTypeSpot, TimestampMs: now,
		Bids: []domain.OrderBookLevel{{Price: 200, Quantity: 2}},
		Asks: []domain.OrderBookLevel{{Price: 201, Quantity: 3}},
	})
	kv := sink.NewMemoryKVStore()
	runner := &Runner{Store: store, MarketRegistry: registry, OpportunityStore: kv}
	runner.publishSharedMarketData(context.Background(), engine.MatchResult{MatchedBaseAssets: []string{"BTC", "ETH"}})

	raw, err := kv.Get(context.Background(), directionalMarketRegistryKey)
	if err != nil {
		t.Fatalf("shared market registry was not published: %v", err)
	}
	var snapshot sharedMarketRegistrySnapshot
	if err := json.Unmarshal([]byte(raw), &snapshot); err != nil {
		t.Fatalf("decode shared registry: %v", err)
	}
	if snapshot.MinimumEligibleCEXs != 2 {
		t.Fatalf("minimum CEX count = %d, want 2", snapshot.MinimumEligibleCEXs)
	}
	rawBook, err := kv.Get(context.Background(), directionalMarketBookPrefix+"okx:BTC/USDT")
	if err != nil {
		t.Fatalf("fresh shared orderbook was not published: %v", err)
	}
	var book sharedMarketBookSnapshot
	if err := json.Unmarshal([]byte(rawBook), &book); err != nil {
		t.Fatalf("decode shared orderbook: %v", err)
	}
	if book.EligibleVenueCount != 2 || book.MidPrice != 100.5 || book.TimestampMs != now {
		t.Fatalf("unexpected shared orderbook payload: %+v", book)
	}
	rawSingleVenueBook, err := kv.Get(context.Background(), directionalMarketBookPrefix+"okx:ETH/USDT")
	if err != nil {
		t.Fatalf("Hedge-selected single-venue ETH orderbook must be published: %v", err)
	}
	var singleVenueBook sharedMarketBookSnapshot
	if err := json.Unmarshal([]byte(rawSingleVenueBook), &singleVenueBook); err != nil {
		t.Fatalf("decode single-venue orderbook: %v", err)
	}
	if singleVenueBook.Exchange != "okx" || singleVenueBook.Symbol != "ETH/USDT" {
		t.Fatalf("unexpected single-venue orderbook payload: %+v", singleVenueBook)
	}
}

