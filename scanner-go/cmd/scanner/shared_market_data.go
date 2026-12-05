package main

import (
	"context"
	"encoding/json"
	"sort"
	"time"

	"nafaz_arb/internal/domain"
	"nafaz_arb/internal/engine"
)

const (
	directionalMarketRegistryKey       = "directional:markets:registry:v1"
	directionalMarketBookPrefix        = "directional:market:book:"
	directionalMarketPricePrefix       = "directional:market:price:"
	directionalMarketRegistrySchema    = "directional.market_registry.v1"
	directionalMarketBookSchema        = "directional.market_book.v1"
	directionalMinimumVenues           = 2
	directionalBookPublishInterval     = 5 * time.Second
	directionalBookPollInterval        = 10 * time.Second
	directionalBookMaxAge              = 15 * time.Second
	directionalBookTTL                 = 15 * time.Second
	directionalRegistryRefreshInterval = 15 * time.Minute
	directionalRegistryTTL             = 20 * time.Minute
)

type sharedMarketDescriptor struct {
	domain.MarketDescriptor
	EligibleVenueCount int      `json:"eligible_venue_count"`
	EligibleExchanges  []string `json:"eligible_exchanges"`
}

type sharedMarketRegistrySnapshot struct {
	SchemaVersion       string                   `json:"schema_version"`
	GeneratedAtMs       int64                    `json:"generated_at_ms"`
	MinimumEligibleCEXs int                      `json:"minimum_eligible_cexs"`
	Markets             []sharedMarketDescriptor `json:"markets"`
}

type sharedMarketBookSnapshot struct {
	SchemaVersion      string                  `json:"schema_version"`
	Exchange           string                  `json:"exchange"`
	Symbol             string                  `json:"symbol"`
	MarketType         domain.MarketType       `json:"market_type"`
	BaseAsset          string                  `json:"base_asset"`
	QuoteAsset         string                  `json:"quote_asset"`
	TimestampMs        int64                   `json:"timestamp_ms"`
	BestBid            float64                 `json:"best_bid"`
	BestAsk            float64                 `json:"best_ask"`
	MidPrice           float64                 `json:"mid_price"`
	Bids               []domain.OrderBookLevel `json:"bids"`
	Asks               []domain.OrderBookLevel `json:"asks"`
	EligibleVenueCount int                     `json:"eligible_venue_count"`
	EligibleExchanges  []string                `json:"eligible_exchanges"`
}

func marketEligibilityKey(desc domain.MarketDescriptor) string {
	return string(desc.MarketType) + ":" + desc.BaseAsset + ":" + desc.QuoteAsset
}

func buildSharedMarketRegistry(
	exchanges []engine.ExchangeMeta,
	registry *engine.MarketRegistry,
	nowMs int64,
) sharedMarketRegistrySnapshot {
	healthy := make(map[string]bool, len(exchanges))
	for _, exchange := range exchanges {
		if exchange.Healthy {
			healthy[exchange.Name] = true
		}
	}

	descriptors := make([]domain.MarketDescriptor, 0)
	venuesByMarket := make(map[string]map[string]struct{})
	for exchange := range healthy {
		for _, desc := range registry.ExchangeMarkets(exchange) {
			if !desc.Active || desc.Validate() != nil {
				continue
			}
			descriptors = append(descriptors, desc)
			key := marketEligibilityKey(desc)
			if venuesByMarket[key] == nil {
				venuesByMarket[key] = make(map[string]struct{})
			}
			venuesByMarket[key][desc.Exchange] = struct{}{}
		}
	}

	markets := make([]sharedMarketDescriptor, 0, len(descriptors))
	for _, desc := range descriptors {
		venues := make([]string, 0, len(venuesByMarket[marketEligibilityKey(desc)]))
		for venue := range venuesByMarket[marketEligibilityKey(desc)] {
			venues = append(venues, venue)
		}
		sort.Strings(venues)
		markets = append(markets, sharedMarketDescriptor{
			MarketDescriptor:   desc,
			EligibleVenueCount: len(venues),
			EligibleExchanges:  venues,
		})
	}
	sort.Slice(markets, func(i, j int) bool {
		if markets[i].MarketType != markets[j].MarketType {
			return markets[i].MarketType < markets[j].MarketType
		}
		if markets[i].BaseAsset != markets[j].BaseAsset {
			return markets[i].BaseAsset < markets[j].BaseAsset
		}
		return markets[i].Exchange < markets[j].Exchange
	})
	return sharedMarketRegistrySnapshot{
		SchemaVersion:       directionalMarketRegistrySchema,
		GeneratedAtMs:       nowMs,
		MinimumEligibleCEXs: directionalMinimumVenues,
		Markets:             markets,
	}
}

func (r *Runner) publishSharedMarketData(ctx context.Context) {
	nowMs := time.Now().UnixMilli()
	r.poolMu.Lock()
	publishRegistry := r.lastSharedRegistryPublishMs == 0 ||
		nowMs-r.lastSharedRegistryPublishMs >= directionalRegistryRefreshInterval.Milliseconds()
	publishBooks := r.lastSharedBookPublishMs == 0 ||
		nowMs-r.lastSharedBookPublishMs >= directionalBookPublishInterval.Milliseconds()
	r.poolMu.Unlock()
	if !publishRegistry && !publishBooks {
		return
	}

	snapshot := buildSharedMarketRegistry(r.Store.AllExchanges(), r.MarketRegistry, nowMs)
	if publishRegistry {
		raw, err := json.Marshal(snapshot)
		if err != nil {
			logJSON("error", "encode shared market registry failed", map[string]any{"error": err.Error()})
		} else if err := r.OpportunityStore.SetTTL(ctx, directionalMarketRegistryKey, string(raw), directionalRegistryTTL); err != nil {
			logJSON("error", "publish shared market registry failed", map[string]any{"error": err.Error()})
		} else {
			r.poolMu.Lock()
			r.lastSharedRegistryPublishMs = nowMs
			r.poolMu.Unlock()
			logJSON("info", "shared market registry refreshed", map[string]any{"markets": len(snapshot.Markets)})
		}
	}
	if !publishBooks {
		return
	}
	published := 0
	for _, market := range snapshot.Markets {
		if market.EligibleVenueCount < directionalMinimumVenues {
			continue
		}
		book, ok := r.Store.GetOrderBook(market.Exchange, market.CanonSymbol)
		if !ok || book == nil || book.TimestampMs <= 0 {
			continue
		}
		ageMs := nowMs - book.TimestampMs
		if ageMs < 0 || ageMs > directionalBookMaxAge.Milliseconds() ||
			len(book.Bids) == 0 || len(book.Asks) == 0 {
			continue
		}
		bestBid, bestAsk := book.Bids[0].Price, book.Asks[0].Price
		if bestBid <= 0 || bestAsk <= 0 || bestAsk < bestBid {
			continue
		}
		payload := sharedMarketBookSnapshot{
			SchemaVersion:      directionalMarketBookSchema,
			Exchange:           market.Exchange,
			Symbol:             string(market.CanonSymbol),
			MarketType:         market.MarketType,
			BaseAsset:          market.BaseAsset,
			QuoteAsset:         market.QuoteAsset,
			TimestampMs:        book.TimestampMs,
			BestBid:            bestBid,
			BestAsk:            bestAsk,
			MidPrice:           (bestBid + bestAsk) / 2,
			Bids:               book.Bids,
			Asks:               book.Asks,
			EligibleVenueCount: market.EligibleVenueCount,
			EligibleExchanges:  market.EligibleExchanges,
		}
		raw, err := json.Marshal(payload)
		if err != nil {
			continue
		}
		key := directionalMarketBookPrefix + market.Exchange + ":" + string(market.CanonSymbol)
		if err := r.OpportunityStore.SetTTL(ctx, key, string(raw), directionalBookTTL); err != nil {
			logJSON("warn", "publish shared market orderbook failed", map[string]any{"key": key, "error": err.Error()})
			continue
		}
		priceKey := directionalMarketPricePrefix + market.Exchange + ":" + string(market.CanonSymbol)
		pricePayload, _ := json.Marshal(map[string]any{
			"schema_version": directionalMarketBookSchema,
			"exchange":       market.Exchange,
			"symbol":         string(market.CanonSymbol),
			"market_type":    market.MarketType,
			"timestamp_ms":   book.TimestampMs,
			"best_bid":       bestBid,
			"best_ask":       bestAsk,
			"mid_price":      payload.MidPrice,
		})
		_ = r.OpportunityStore.SetTTL(ctx, priceKey, string(pricePayload), directionalBookTTL)
		published++
	}
	r.poolMu.Lock()
	r.lastSharedBookPublishMs = nowMs
	r.poolMu.Unlock()
	if published > 0 {
		logJSON("debug", "shared market orderbooks refreshed", map[string]any{"published": published})
	}
}

func eligibleSharedMarkets(snapshot sharedMarketRegistrySnapshot) []sharedMarketDescriptor {
	out := make([]sharedMarketDescriptor, 0, len(snapshot.Markets))
	for _, market := range snapshot.Markets {
		if market.EligibleVenueCount >= directionalMinimumVenues {
			out = append(out, market)
		}
	}
	return out
}

 // hedgeSelectedSharedMarkets restricts Directional to base assets selected by
 // Hedge's route matcher, while retaining every eligible venue/market type for
 // those assets. Hedge selection is structural and does not depend on whether
 // the funding/basis evaluator ultimately publishes a profitable arb signal.
func hedgeSelectedSharedMarkets(snapshot sharedMarketRegistrySnapshot, match engine.MatchResult) []sharedMarketDescriptor {
	selectedBases := make(map[string]struct{}, len(match.MatchedBaseAssets))
	for _, base := range match.MatchedBaseAssets {
		if base = strings.TrimSpace(base); base != "" {
			selectedBases[base] = struct{}{}
		}
	}
	out := make([]sharedMarketDescriptor, 0)
	for _, market := range eligibleSharedMarkets(snapshot) {
		if _, ok := selectedBases[market.BaseAsset]; ok {
			out = append(out, market)
		}
	}
	return out
}

func (r *Runner) shouldPollDirectionalBook(key string, nowMs int64) bool {
	r.pollMu.Lock()
	defer r.pollMu.Unlock()
	last := r.lastDirectionalBookPollMs[key]
	if last == 0 || nowMs-last >= directionalBookPollInterval.Milliseconds() {
		r.lastDirectionalBookPollMs[key] = nowMs
		return true
	}
	return false
}

func selectedSharedMarketKeys(snapshot sharedMarketRegistrySnapshot) map[string]bool {
	type aggregate struct {
		marketType domain.MarketType
		baseAsset  string
		quoteAsset string
		volume     float64
	}
	aggregates := make(map[string]aggregate)
	for _, market := range eligibleSharedMarkets(snapshot) {
		key := string(market.MarketType) + ":" + market.BaseAsset + ":" + market.QuoteAsset
		item := aggregates[key]
		item.marketType = market.MarketType
		item.baseAsset = market.BaseAsset
		item.quoteAsset = market.QuoteAsset
		item.volume += market.Volume24hUSDT
		aggregates[key] = item
	}
	ranked := make([]aggregate, 0, len(aggregates))
	for _, item := range aggregates {
		ranked = append(ranked, item)
	}
	sort.Slice(ranked, func(i, j int) bool {
		if ranked[i].marketType != ranked[j].marketType {
			return ranked[i].marketType < ranked[j].marketType
		}
		if ranked[i].volume != ranked[j].volume {
			return ranked[i].volume > ranked[j].volume
		}
		if ranked[i].baseAsset != ranked[j].baseAsset {
			return ranked[i].baseAsset < ranked[j].baseAsset
		}
		return ranked[i].quoteAsset < ranked[j].quoteAsset
	})
	selectedBases := make(map[string]bool)
	counts := make(map[domain.MarketType]int)
	for _, item := range ranked {
		if counts[item.marketType] >= 20 {
			continue
		}
		counts[item.marketType]++
		selectedBases[string(item.marketType)+":"+item.baseAsset+":"+item.quoteAsset] = true
	}
	selected := make(map[string]bool)
	for _, market := range eligibleSharedMarkets(snapshot) {
		if selectedBases[string(market.MarketType)+":"+market.BaseAsset+":"+market.QuoteAsset] {
			selected[market.Exchange+":"+string(market.CanonSymbol)] = true
		}
	}
	return selected
}

// scheduleDirectionalBookPoll reuses the Hedge scanner adapters and StateStore.
// Streamed symbols are never overwritten with REST snapshots; only other common
// Directional markets are refreshed here, at a bounded 10-second cadence.
func (r *Runner) scheduleDirectionalBookPoll(ctx context.Context, matchRes engine.MatchResult) {
	nowMs := time.Now().UnixMilli()
	registrySnapshot := buildSharedMarketRegistry(r.Store.AllExchanges(), r.MarketRegistry, nowMs)
	selected := selectedSharedMarketKeys(registrySnapshot)
	hedgeSelected := make(map[string]map[domain.CanonSymbol]bool)
	for exchange, markets := range matchRes.PollingTargets {
		hedgeSelected[exchange] = make(map[domain.CanonSymbol]bool)
		for _, market := range markets {
			hedgeSelected[exchange][market.CanonSymbol] = true
		}
	}
	sems := make(map[string]chan struct{})
	for exchange := range r.Adapters {
		sems[exchange] = make(chan struct{}, 4)
	}
	for _, market := range eligibleSharedMarkets(registrySnapshot) {
		key := market.Exchange + ":" + string(market.CanonSymbol)
		if !selected[key] {
			continue
		}
		if r.isBookStreamed(market.Exchange, market.CanonSymbol) {
			continue
		}
		if hedgeSelected[market.Exchange][market.CanonSymbol] {
			if book, ok := r.Store.GetOrderBook(market.Exchange, market.CanonSymbol); ok && book != nil {
				ageMs := nowMs - book.TimestampMs
				if ageMs >= 0 && ageMs <= directionalBookMaxAge.Milliseconds() {
					continue
				}
			}
		}
		ad := r.Adapters[market.Exchange]
		if ad == nil || !r.shouldPollDirectionalBook(key, nowMs) {
			continue
		}
		taskKey := "directional-book:" + key
		if !r.tryAcquireTask(taskKey) {
			continue
		}
		market := market
		sem := sems[market.Exchange]
		go func() {
			defer r.releaseTask(taskKey)
			select {
			case sem <- struct{}{}:
				defer func() { <-sem }()
			case <-ctx.Done():
				return
			}
			pollCtx, cancel := context.WithTimeout(ctx, 5*time.Second)
			defer cancel()
			book, err := ad.FetchOrderBook(pollCtx, market.CanonSymbol)
			if err != nil || book == nil {
				if err != nil {
					logJSON("warn", "shared Directional orderbook poll failed", map[string]any{
						"exchange": market.Exchange, "symbol": market.CanonSymbol, "error": err.Error(),
					})
				}
				return
			}
			r.Store.UpdateOrderBook(book)
		}()
	}
}
