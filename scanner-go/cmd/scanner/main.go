package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"os/signal"
	"sort"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"

	"nafaz_arb/internal/adapter"
	"nafaz_arb/internal/adapter/bybit"
	"nafaz_arb/internal/adapter/mexc"
	"nafaz_arb/internal/adapter/okx"
	"nafaz_arb/internal/directional"
	"nafaz_arb/internal/domain"
	"nafaz_arb/internal/engine"
	"nafaz_arb/internal/sink"
)

type logEntry struct {
	Time    string         `json:"time"`
	Level   string         `json:"level"`
	Message string         `json:"msg"`
	Fields  map[string]any `json:"fields,omitempty"`
}

func logJSON(level, msg string, fields map[string]any) {
	entry := logEntry{
		Time:    time.Now().UTC().Format(time.RFC3339Nano),
		Level:   level,
		Message: msg,
		Fields:  fields,
	}
	b, _ := json.Marshal(entry)
	fmt.Println(string(b))
}

func newRedisClientFromEnv(addr string, timeout time.Duration) (*sink.RESPClient, error) {
	username := strings.TrimSpace(os.Getenv("REDIS_USERNAME"))
	password := os.Getenv("REDIS_PASSWORD")
	if username != "" && password == "" {
		return nil, fmt.Errorf("REDIS_USERNAME requires REDIS_PASSWORD")
	}
	tlsEnabled := false
	if raw := strings.TrimSpace(os.Getenv("REDIS_TLS")); raw != "" {
		parsed, err := strconv.ParseBool(raw)
		if err != nil {
			return nil, fmt.Errorf("invalid REDIS_TLS: %w", err)
		}
		tlsEnabled = parsed
	}
	return sink.NewRESPClientWithOptions(sink.RESPClientOptions{
		Addr: addr, Timeout: timeout, Username: username, Password: password,
		TLSEnabled: tlsEnabled, ServerName: strings.TrimSpace(os.Getenv("REDIS_TLS_SERVER_NAME")),
	}), nil
}

func BuildDefaultRegistry() *adapter.Registry {
	reg := adapter.NewRegistry()
	reg.Register("okx", okx.NewAdapter)
	reg.Register("bybit", bybit.NewAdapter)
	reg.Register("mexc", mexc.NewAdapter)
	return reg
}

type Runner struct {
	ScannerCfg                  *domain.ScannerConfig
	ExchangesCfg                *domain.ExchangesConfig
	Registry                    *adapter.Registry
	Adapters                    map[string]adapter.ExchangeAdapter
	MarketRegistry              *engine.MarketRegistry
	Store                       *engine.StateStore
	Evaluator                   *engine.MatrixEvaluator
	Publisher                   *sink.SignalPublisher
	OpportunityStore            sink.KVStore
	poolMu                      sync.Mutex
	poolPublishInFlight         bool
	lastPoolPublishMs           int64
	lastSharedBookPublishMs     int64
	lastSharedRegistryPublishMs int64
	lastDirectionalBookPollMs   map[string]int64
	ohlcvCache                  *ohlcvCache
	streamMu                    sync.RWMutex
	streamedBookMarkets         map[string]bool
	orderBookStreamsEnabled     bool
	orderBookStreamCancels      map[string]context.CancelFunc
	orderBookStreamSymbols      map[string]string
	pollMu                      sync.Mutex
	batchCursor                 int
	lastDiscoveryPollMs         map[string]int64
	lastFundingPollMs           map[string]int64
	lastCollatPollMs            map[string]int64
	inFlightTasks               map[string]struct{}
}

func NewRunner(scannerCfg *domain.ScannerConfig, exchangesCfg *domain.ExchangesConfig, reg *adapter.Registry, kv sink.KVStore) (*Runner, error) {
	store := engine.NewStateStore()
	marketReg := engine.NewMarketRegistry()
	store.SetMarketRegistry(marketReg)
	adapters := make(map[string]adapter.ExchangeAdapter)

	for name, exCfg := range exchangesCfg.Exchanges {
		if !exCfg.Enabled {
			continue
		}
		ad, err := reg.Create(name, exCfg)
		if err != nil {
			return nil, fmt.Errorf("init adapter %s: %w", name, err)
		}
		adapters[name] = ad
		store.UpsertExchange(engine.ExchangeMeta{
			Name:         name,
			Healthy:      true,
			Capabilities: ad.Capabilities(),
			SpotTakerFee: exCfg.SpotTakerFee,
			PerpTakerFee: exCfg.PerpTakerFee,
		})
	}

	var redisStore *sink.RESPClient
	if strings.TrimSpace(scannerCfg.Engine.RedisAddr) != "" {
		var redisErr error
		redisStore, redisErr = newRedisClientFromEnv(scannerCfg.Engine.RedisAddr, 2*time.Second)
		if redisErr != nil {
			return nil, fmt.Errorf("initialize Redis transport: %w", redisErr)
		}
	}
	opportunityStore := kv
	if opportunityStore == nil {
		if redisStore != nil {
			opportunityStore = redisStore
		} else {
			opportunityStore = sink.NewMemoryKVStore()
		}
	}
	if kv == nil {
		if scannerCfg.Engine.DryRun {
			kv = sink.NewMemoryKVStore()
		} else {
			if redisStore == nil {
				return nil, fmt.Errorf("Redis address is required outside dry-run mode")
			}
			kv = redisStore
		}
	}

	pub := sink.NewSignalPublisher(kv, scannerCfg.Engine)
	_ = pub.ResetRejectionStats(context.Background())

	return &Runner{
		ScannerCfg:                scannerCfg,
		ExchangesCfg:              exchangesCfg,
		Registry:                  reg,
		Adapters:                  adapters,
		MarketRegistry:            marketReg,
		Store:                     store,
		Evaluator:                 engine.NewMatrixEvaluator(scannerCfg, store),
		Publisher:                 pub,
		OpportunityStore:          opportunityStore,
		lastDiscoveryPollMs:       make(map[string]int64),
		lastFundingPollMs:         make(map[string]int64),
		lastCollatPollMs:          make(map[string]int64),
		lastDirectionalBookPollMs: make(map[string]int64),
		ohlcvCache:                newOHLCVCache(),
		streamedBookMarkets:       make(map[string]bool),
		orderBookStreamCancels:    make(map[string]context.CancelFunc),
		orderBookStreamSymbols:    make(map[string]string),
		inFlightTasks:             make(map[string]struct{}),
	}, nil
}

func (r *Runner) shouldRefreshDiscovery(name string, intervalSec int, nowMs int64) bool {
	if intervalSec <= 0 {
		intervalSec = 300
	}
	r.pollMu.Lock()
	defer r.pollMu.Unlock()
	last := r.lastDiscoveryPollMs[name]
	if last == 0 || (nowMs-last) >= int64(intervalSec)*1000 {
		r.lastDiscoveryPollMs[name] = nowMs
		return true
	}
	return false
}

func (r *Runner) tryAcquireTask(taskKey string) bool {
	r.pollMu.Lock()
	defer r.pollMu.Unlock()
	if _, busy := r.inFlightTasks[taskKey]; busy {
		return false
	}
	r.inFlightTasks[taskKey] = struct{}{}
	return true
}

func (r *Runner) releaseTask(taskKey string) {
	r.pollMu.Lock()
	delete(r.inFlightTasks, taskKey)
	r.pollMu.Unlock()
}

func (r *Runner) DiscoverMarkets(ctx context.Context, force bool) {
	discCtx, cancel := context.WithTimeout(ctx, 15*time.Second)
	defer cancel()

	nowMs := time.Now().UnixMilli()
	var wg sync.WaitGroup
	for name, ad := range r.Adapters {
		exCfg := r.ExchangesCfg.Exchanges[name]
		discCfg := exCfg.EffectiveDiscoveryConfig()
		if !force && !r.shouldRefreshDiscovery(name, discCfg.RefreshIntervalSec, nowMs) {
			continue
		}
		if force {
			r.pollMu.Lock()
			r.lastDiscoveryPollMs[name] = nowMs
			r.pollMu.Unlock()
		}
		wg.Add(1)
		go func(exName string, exAdapter adapter.ExchangeAdapter, cfg domain.ExchangeConfig) {
			defer wg.Done()
			r.discoverSingleExchange(discCtx, exName, exAdapter, cfg, nowMs)
		}(name, ad, exCfg)
	}
	wg.Wait()
}

func (r *Runner) discoverSingleExchange(
	ctx context.Context,
	name string,
	ad adapter.ExchangeAdapter,
	exCfg domain.ExchangeConfig,
	nowMs int64,
) {
	var discovered []domain.MarketDescriptor
	var err error
	if exCfg.EffectiveDiscoveryConfig().Enabled {
		discovered, err = ad.FetchMarkets(ctx)
		if err != nil {
			logJSON("warn", "market discovery failed; keeping existing registry state", map[string]any{
				"exchange": name,
				"err":      err.Error(),
			})
			if len(r.MarketRegistry.ExchangeMarkets(name)) > 0 {
				return
			}
		}
	}
	if len(discovered) == 0 {
		caps := ad.Capabilities()
		discovered = engine.BuildAllowlistFallbackDescriptors(name, caps.HasSpot, caps.HasPerp, ad.ToRawSymbol, exCfg, nowMs)
	}
	if len(discovered) == 0 && err != nil {
		return
	}
	added, removed := r.MarketRegistry.UpdateExchangeMarkets(name, exCfg, discovered, nowMs)
	for _, rem := range removed {
		r.Store.RemoveMarket(name, rem.CanonSymbol)
		r.pollMu.Lock()
		delete(r.lastFundingPollMs, name+":"+string(rem.CanonSymbol))
		r.pollMu.Unlock()
	}
	logJSON("info", "market discovery updated", map[string]any{
		"exchange":       name,
		"active_markets": len(r.MarketRegistry.ExchangeMarkets(name)),
		"added":          len(added),
		"removed":        len(removed),
	})
}

func (r *Runner) MatchMarkets() engine.MatchResult {
	return r.MarketRegistry.MatchUniverse(r.Store.AllExchanges(), r.ScannerCfg.RoutePolicies, r.minProfileVolume())
}

func streamMarketKey(exchange string, symbol domain.CanonSymbol) string {
	return exchange + ":" + string(symbol)
}

func (r *Runner) StartOrderBookStreams(ctx context.Context) {
	r.streamMu.Lock()
	r.orderBookStreamsEnabled = true
	r.streamMu.Unlock()
	r.refreshOrderBookStreams(ctx)
}

func (r *Runner) refreshOrderBookStreams(ctx context.Context) {
	matchRes := r.MatchMarkets()
	for name, ad := range r.Adapters {
		streamer, supportsStream := ad.(adapter.OrderBookStreamer)
		if !supportsStream || strings.TrimSpace(r.ExchangesCfg.Exchanges[name].WSURL) == "" {
			continue
		}
		markets := matchRes.PollingTargets[name]
		sort.Slice(markets, func(i, j int) bool { return markets[i].CanonSymbol < markets[j].CanonSymbol })
		fingerprintParts := make([]string, 0, len(markets))
		for _, market := range markets {
			fingerprintParts = append(fingerprintParts, fmt.Sprintf("%s:%.8f:%.8f", market.CanonSymbol, market.Volume24hUSDT, market.ContractMultiplier))
		}
		fingerprint := strings.Join(fingerprintParts, ",")
		r.streamMu.Lock()
		if r.orderBookStreamSymbols[name] == fingerprint {
			r.streamMu.Unlock()
			continue
		}
		if cancel := r.orderBookStreamCancels[name]; cancel != nil {
			cancel()
		}
		for key := range r.streamedBookMarkets {
			if strings.HasPrefix(key, name+":") {
				delete(r.streamedBookMarkets, key)
			}
		}
		delete(r.orderBookStreamCancels, name)
		r.orderBookStreamSymbols[name] = fingerprint
		if len(markets) == 0 {
			r.streamMu.Unlock()
			continue
		}
		streamCtx, cancel := context.WithCancel(ctx)
		r.orderBookStreamCancels[name] = cancel
		for _, market := range markets {
			r.streamedBookMarkets[streamMarketKey(name, market.CanonSymbol)] = true
		}
		r.streamMu.Unlock()
		events := streamer.StreamOrderBooks(streamCtx, markets)
		logJSON("info", "orderbook websocket stream starting from hedge matcher", map[string]any{"exchange": name, "markets": len(markets)})
		go r.consumeOrderBookStream(streamCtx, name, markets, events)
	}
}

func (r *Runner) consumeOrderBookStream(ctx context.Context, exchange string, markets []domain.MarketDescriptor, events <-chan adapter.OrderBookStreamEvent) {
	intervalUpdates := make(map[string]int64)
	lastExchangeDelay := make(map[string]int64)
	streamErrors := int64(0)
	ticker := time.NewTicker(60 * time.Second)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case event, ok := <-events:
			if !ok {
				if ctx.Err() != nil {
					return
				}
				logJSON("error", "orderbook websocket stream stopped", map[string]any{"exchange": exchange})
				return
			}
			if event.Err != nil {
				streamErrors++
				logJSON("warn", "orderbook websocket stream error; reconnecting", map[string]any{"exchange": exchange, "error": event.Err.Error(), "errors": streamErrors})
				continue
			}
			if event.Snapshot == nil {
				continue
			}
			r.Store.UpdateOrderBook(event.Snapshot)
			symbol := string(event.Snapshot.CanonSymbol)
			intervalUpdates[symbol]++
			if event.Snapshot.ExchangeTimestampMs > 0 {
				lastExchangeDelay[symbol] = event.Snapshot.TimestampMs - event.Snapshot.ExchangeTimestampMs
			}
		case <-ticker.C:
			nowMs := time.Now().UnixMilli()
			ages := make(map[string]int64, len(markets))
			for _, market := range markets {
				age := int64(-1)
				if book, ok := r.Store.GetOrderBook(exchange, market.CanonSymbol); ok && book != nil {
					age = nowMs - book.TimestampMs
				}
				ages[string(market.CanonSymbol)] = age
			}
			logJSON("info", "orderbook websocket feed health", map[string]any{
				"exchange": exchange, "updates_last_60s": intervalUpdates,
				"book_age_ms": ages, "receive_minus_exchange_ts_ms": lastExchangeDelay,
				"stream_errors_last_60s": streamErrors,
			})
			intervalUpdates = make(map[string]int64)
			lastExchangeDelay = make(map[string]int64)
			streamErrors = 0
		}
	}
}

func (r *Runner) isBookStreamed(exchange string, symbol domain.CanonSymbol) bool {
	r.streamMu.RLock()
	defer r.streamMu.RUnlock()
	return r.streamedBookMarkets[streamMarketKey(exchange, symbol)]
}

func (r *Runner) shouldPollCollateral(name string, intervalSec int, nowMs int64) bool {
	if intervalSec <= 0 {
		return true
	}
	r.pollMu.Lock()
	defer r.pollMu.Unlock()
	last := r.lastCollatPollMs[name]
	if last == 0 || (nowMs-last) >= int64(intervalSec)*1000 {
		r.lastCollatPollMs[name] = nowMs
		return true
	}
	return false
}

func (r *Runner) shouldPollFunding(key string, sym domain.CanonSymbol, exName string, cfg domain.PollingConfig, nowMs int64) bool {
	intervalSec := cfg.FundingIntervalSec
	if snap, ok := r.Store.GetFunding(exName, sym); ok && snap != nil && snap.NextSettlementMs > nowMs {
		if (snap.NextSettlementMs-nowMs) <= 2*60*1000 && cfg.FundingFastIntervalSec > 0 {
			intervalSec = cfg.FundingFastIntervalSec
		}
	}
	if intervalSec <= 0 {
		return true
	}
	r.pollMu.Lock()
	defer r.pollMu.Unlock()
	last := r.lastFundingPollMs[key]
	if last == 0 || (nowMs-last) >= int64(intervalSec)*1000 {
		r.lastFundingPollMs[key] = nowMs
		return true
	}
	return false
}

func (r *Runner) PollOnce(ctx context.Context) {
	r.DiscoverMarkets(ctx, false)
	r.streamMu.RLock()
	streamsEnabled := r.orderBookStreamsEnabled
	r.streamMu.RUnlock()
	if streamsEnabled {
		r.refreshOrderBookStreams(ctx)
	}
	matchRes := r.MatchMarkets()

	r.pollMu.Lock()
	batchTargets, nextCursor := engine.SelectSynchronizedPollBatch(matchRes, r.minProfileVolume(), 8, r.batchCursor)
	r.batchCursor = nextCursor
	r.pollMu.Unlock()

	pollTimeout := time.Duration(r.ScannerCfg.Engine.TickIntervalMs) * time.Millisecond
	if pollTimeout <= 0 {
		pollTimeout = 2 * time.Second
	}
	pollCtx, cancel := context.WithTimeout(ctx, pollTimeout)
	defer cancel()

	var wg sync.WaitGroup
	for name, ad := range r.Adapters {
		fullTargets := matchRes.PollingTargets[name]
		// Retain every discovered market so shared Directional orderbooks survive
		// between the Hedge route-matrix polling cycles.
		r.Store.RetainExchangeMarkets(name, r.MarketRegistry.ExchangeMarkets(name))
		r.scheduleExchangePoll(pollCtx, &wg, name, ad, batchTargets[name], len(fullTargets))
	}
	r.scheduleDirectionalBookPoll(ctx, matchRes)
	wg.Wait()
	r.publishSharedMarketData(ctx, matchRes)
	// Poll ctx may already be exhausted when MEXC fetches time out; publishing
	// must not inherit that near-expired deadline or every Redis dial fails.
	poolCtx, poolCancel := context.WithTimeout(context.Background(), 20*time.Second)
	r.publishDirectionalOpportunityPool(poolCtx)
	poolCancel()
}

// publishDirectionalOpportunityPool publishes normalized OHLCV snapshots for markets
// that are independently listed on at least two healthy CEXs for the same market type.
func (r *Runner) publishDirectionalOpportunityPool(ctx context.Context) {
	r.poolMu.Lock()
	nowMs := time.Now().UnixMilli()
	if r.poolPublishInFlight || (r.lastPoolPublishMs > 0 && nowMs-r.lastPoolPublishMs < 60_000) {
		r.poolMu.Unlock()
		return
	}
	r.poolPublishInFlight = true
	r.poolMu.Unlock()
	defer func() {
		r.poolMu.Lock()
		r.poolPublishInFlight = false
		r.poolMu.Unlock()
	}()

	type target struct {
		ad                 adapter.ExchangeAdapter
		desc               domain.MarketDescriptor
		eligibleVenueCount int
		eligibleExchanges  []string
	}
	registrySnapshot := buildSharedMarketRegistry(r.Store.AllExchanges(), r.MarketRegistry, nowMs)
	matchRes := r.MatchMarkets()
	// Directional's asset universe is sourced only from Hedge route matching.
	// Match selection is independent of profitability/funding rejection.
	hedgeSelectedMarkets := hedgeSelectedSharedMarkets(registrySnapshot, matchRes)
	var targets []target
	for _, market := range hedgeSelectedMarkets {
		ad := r.Adapters[market.Exchange]
		if ad == nil {
			continue
		}
		if _, ok := ad.(adapter.OHLCVProvider); !ok {
			continue
		}
		targets = append(targets, target{
			ad: ad, desc: market.MarketDescriptor,
			eligibleVenueCount: market.EligibleVenueCount,
			eligibleExchanges:  market.EligibleExchanges,
		})
	}
	sort.Slice(targets, func(i, j int) bool {
		if targets[i].desc.BaseAsset != targets[j].desc.BaseAsset {
			return targets[i].desc.BaseAsset < targets[j].desc.BaseAsset
		}
		if targets[i].desc.MarketType != targets[j].desc.MarketType {
			return targets[i].desc.MarketType < targets[j].desc.MarketType
		}
		if targets[i].desc.Exchange != targets[j].desc.Exchange {
			return targets[i].desc.Exchange < targets[j].desc.Exchange
		}
		return targets[i].desc.CanonSymbol < targets[j].desc.CanonSymbol
	})
	// The Hedge matcher chooses the assets; once selected, retain every
	// eligible venue/market type for those assets for Directional comparison.
	if len(targets) > directional.MaxOpportunityPoolEntries {
		r.clearDirectionalOpportunityPool(ctx, nowMs,
			"Directional Hedge-selected target set exceeds consumer entry limit; cleared before OHLCV fetch",
			map[string]any{"target_markets": len(targets), "limit": directional.MaxOpportunityPoolEntries,
				"hedge_selected_base_assets": len(matchRes.MatchedBaseAssets)})
		return
	}
	type result struct {
		opportunity directional.Opportunity
		exchange    string
		symbol      string
		failedTF    string
		fetchErr    error
	}
	results := make(chan result, len(targets))
	sem := make(chan struct{}, 6)
	var wg sync.WaitGroup
	for _, item := range targets {
		item := item
		wg.Add(1)
		go func() {
			defer wg.Done()
			select {
			case sem <- struct{}{}:
			case <-ctx.Done():
				return
			}
			defer func() { <-sem }()
			provider := item.ad.(adapter.OHLCVProvider)
			candles := make(map[string][]directional.Candle, 5)
			cacheNow := time.Now()
			for tf, limit := range map[string]int{"1d": 60, "4h": 80, "1h": 30, "15m": 30, "5m": 30} {
				rows, err := r.ohlcvCache.fetch(ctx, provider, item.desc.Exchange, item.desc.CanonSymbol, tf, limit, cacheNow)
				if err != nil || len(rows) == 0 {
					if err == nil {
						err = fmt.Errorf("no candles returned")
					}
					results <- result{
						exchange: item.desc.Exchange,
						symbol:   string(item.desc.CanonSymbol),
						failedTF: tf,
						fetchErr: err,
					}
					return
				}
				for _, row := range rows {
					candles[tf] = append(candles[tf], directional.Candle{
						TimestampMs: row.TimestampMs, Open: row.Open, High: row.High,
						Low: row.Low, Close: row.Close, Volume: row.Volume, Closed: row.Closed,
					})
				}
			}
			status, reason := "route_eligible", "selected_by_hedge_route_matrix"
			results <- result{opportunity: directional.Opportunity{
				SchemaVersion: directional.SchemaVersion,
				OpportunityID: item.desc.Exchange + ":" + string(item.desc.CanonSymbol),
				Exchange:      item.desc.Exchange, Symbol: string(item.desc.CanonSymbol),
				MarketType: string(item.desc.MarketType), HedgeStatus: status, HedgeReason: reason,
				EligibleVenueCount: item.eligibleVenueCount,
				EligibleExchanges:  item.eligibleExchanges,
				MarketData:         directional.MarketData{SnapshotTimestampMs: time.Now().UnixMilli(), Candles: candles},
			}}
		}()
	}
	wg.Wait()
	close(results)
	pool := make([]directional.Opportunity, 0, len(targets))
	failuresByExchange := make(map[string]int)
	failuresByTimeframe := make(map[string]int)
	failureSamples := make([]string, 0, 5)
	totalFetchFailures := 0
	for item := range results {
		if item.fetchErr != nil {
			totalFetchFailures++
			failuresByExchange[item.exchange]++
			failuresByTimeframe[item.failedTF]++
			if len(failureSamples) < cap(failureSamples) {
				failureSamples = append(failureSamples, fmt.Sprintf(
					"%s %s %s: %v", item.exchange, item.symbol, item.failedTF, item.fetchErr,
				))
			}
			continue
		}
		pool = append(pool, item.opportunity)
	}
	if len(failuresByExchange) > 0 {
		logJSON("warn", "directional OHLCV snapshots omitted after fetch failures", map[string]any{
			"failed_snapshots":      totalFetchFailures,
			"failures_by_exchange":  failuresByExchange,
			"failures_by_timeframe": failuresByTimeframe,
			"samples":               failureSamples,
		})
	}
	if len(pool) == 0 {
		// Remove the previous active universe immediately when Hedge has no
		// selected eligible assets; do not reuse an obsolete pool until TTL.
		r.clearDirectionalOpportunityPool(ctx, nowMs,
			"directional opportunity pool cleared; Hedge selected no eligible assets",
			map[string]any{"hedge_selected_base_assets": len(matchRes.MatchedBaseAssets)})
		return
	}
	if len(pool) > directional.MaxOpportunityPoolEntries {
		r.clearDirectionalOpportunityPool(ctx, nowMs,
			"directional opportunity pool exceeds consumer entry limit; cleared",
			map[string]any{"opportunities": len(pool), "limit": directional.MaxOpportunityPoolEntries,
				"hedge_selected_base_assets": len(matchRes.MatchedBaseAssets)})
		return
	}
	sort.Slice(pool, func(i, j int) bool {
		if pool[i].Exchange != pool[j].Exchange {
			return pool[i].Exchange < pool[j].Exchange
		}
		if pool[i].MarketType != pool[j].MarketType {
			return pool[i].MarketType < pool[j].MarketType
		}
		return pool[i].Symbol < pool[j].Symbol
	})
	assets := make(map[string][]directional.Opportunity)
	for _, opportunity := range pool {
		base := opportunity.Symbol
		if separator := strings.IndexByte(base, '/'); separator >= 0 {
			base = base[:separator]
		}
		if base == "" {
			logJSON("error", "directional universe contains a market without a base asset", map[string]any{"symbol": opportunity.Symbol})
			return
		}
		assets[base] = append(assets[base], opportunity)
	}
	universe := directional.UniverseSnapshot{
		SchemaVersion: directional.UniverseSchemaVersion,
		Version:       nowMs, GeneratedAtMs: nowMs, Status: "ready",
		MarketCount: len(pool), Assets: assets,
	}
	raw, err := json.Marshal(universe)
	if err != nil {
		logJSON("error", "encode directional universe snapshot failed", map[string]any{"error": err.Error()})
		return
	}
	if len(raw) > directional.MaxOpportunityPoolBytes {
		r.clearDirectionalOpportunityPool(ctx, nowMs,
			"directional opportunity pool exceeds consumer payload limit; cleared",
			map[string]any{"payload_bytes": len(raw), "limit_bytes": directional.MaxOpportunityPoolBytes,
				"hedge_selected_base_assets": len(matchRes.MatchedBaseAssets)})
		return
	}
	for _, opportunity := range pool {
		snapshot, marshalErr := json.Marshal(opportunity)
		if marshalErr != nil {
			logJSON("error", "encode directional market snapshot failed", map[string]any{
				"exchange": opportunity.Exchange, "symbol": opportunity.Symbol, "error": marshalErr.Error(),
			})
			r.clearDirectionalOpportunityPool(ctx, nowMs,
				"Directional universe cleared after per-market snapshot encoding failure",
				map[string]any{"exchange": opportunity.Exchange, "symbol": opportunity.Symbol})
			return
		}
		key := "directional:opportunity:" + opportunity.Exchange + ":" + opportunity.Symbol
		// Fresh 3s deadline per snapshot: the loop can exceed the outer pool
		// budget, and a near-expired ctx makes the Redis dial fail closed.
		keyCtx, keyCancel := context.WithTimeout(context.Background(), 3*time.Second)
		err := r.OpportunityStore.SetTTL(keyCtx, key, string(snapshot), directionalSnapshotTTL)
		keyCancel()
		if err != nil {
			logJSON("error", "publish directional opportunity snapshot failed", map[string]any{"key": key, "error": err.Error()})
			r.clearDirectionalOpportunityPool(ctx, nowMs, "Directional universe cleared after per-market snapshot publication failure", map[string]any{"key": key})
			return
		}
	}
	{
		poolSetCtx, poolSetCancel := context.WithTimeout(context.Background(), 3*time.Second)
		err := r.OpportunityStore.SetTTL(poolSetCtx, directional.OpportunityPoolKey, string(raw), directionalSnapshotTTL)
		poolSetCancel()
		if err != nil {
			logJSON("error", "publish directional pool failed", map[string]any{"error": err.Error()})
			// Best-effort removal prevents consumers from reusing the previous
			// active universe. Python and Go consumers independently reject
			// envelopes older than 90 seconds if Redis cannot complete this DEL.
			r.clearDirectionalOpportunityPool(ctx, nowMs,
				"Directional universe cleared after atomic snapshot publication failure",
				map[string]any{"error": err.Error(), "payload_bytes": len(raw)})
			return
		}
	}
	r.poolMu.Lock()
	r.lastPoolPublishMs = time.Now().UnixMilli()
	r.poolMu.Unlock()
	logJSON("info", "directional Hedge universe snapshot refreshed", map[string]any{
		"markets": len(pool), "assets": len(assets), "version": nowMs, "hedge_selected_base_assets": len(matchRes.MatchedBaseAssets),
	})
}

func (r *Runner) clearDirectionalOpportunityPool(ctx context.Context, nowMs int64, message string, fields map[string]any) bool {
	if err := r.OpportunityStore.Del(ctx, directional.OpportunityPoolKey); err != nil {
		logJSON("error", "clear directional opportunity pool failed", map[string]any{"reason": message, "error": err.Error()})
		return false
	}
	r.poolMu.Lock()
	r.lastPoolPublishMs = nowMs
	r.poolMu.Unlock()
	logJSON("warn", message, fields)
	return true
}

func (r *Runner) minProfileVolume() float64 {
	var minVol float64
	for i, p := range r.ScannerCfg.Profiles {
		if i == 0 || (p.MinVolume24hUSDT > 0 && p.MinVolume24hUSDT < minVol) {
			minVol = p.MinVolume24hUSDT
		}
	}
	return minVol
}

func (r *Runner) scheduleExchangePoll(
	ctx context.Context,
	wg *sync.WaitGroup,
	name string,
	ad adapter.ExchangeAdapter,
	targets []domain.MarketDescriptor,
	totalMatched int,
) {
	exCfg := r.ExchangesCfg.Exchanges[name]
	caps := ad.Capabilities()
	nowMs := time.Now().UnixMilli()

	if caps.HasCollateralInfo && r.shouldPollCollateral(name, exCfg.Polling.CollateralIntervalSec, nowMs) {
		colKey := "collat:" + name
		if r.tryAcquireTask(colKey) {
			wg.Add(1)
			go func() {
				defer r.releaseTask(colKey)
				r.pollCollateral(ctx, wg, ad)
			}()
		}
	}

	maxConc := exCfg.Polling.MaxConcurrentPolls
	if maxConc <= 0 {
		maxConc = 8
	}
	sem := make(chan struct{}, maxConc)

	for _, desc := range targets {
		taskKey := name + ":" + string(desc.CanonSymbol)
		if !r.tryAcquireTask(taskKey) {
			continue
		}
		wg.Add(1)
		go func(d domain.MarketDescriptor, key string) {
			defer r.releaseTask(key)
			select {
			case sem <- struct{}{}:
				defer func() { <-sem }()
			case <-ctx.Done():
				wg.Done()
				return
			}
			r.pollTargetDescriptor(ctx, wg, name, ad, d, exCfg.Polling, nowMs, r.isBookStreamed(name, d.CanonSymbol))
		}(desc, taskKey)
	}
	_ = r.Publisher.UpdateExchangeHealth(ctx, name, "healthy", nowMs, totalMatched, 0)
}

func (r *Runner) pollTargetDescriptor(
	ctx context.Context,
	wg *sync.WaitGroup,
	exName string,
	ad adapter.ExchangeAdapter,
	desc domain.MarketDescriptor,
	pollCfg domain.PollingConfig,
	nowMs int64,
	bookStreamed bool,
) {
	switch desc.MarketType {
	case domain.MarketTypeSpot:
		if bookStreamed {
			wg.Done()
			return
		}
		r.pollSpotSymbol(ctx, wg, ad, desc.BaseAsset)
	case domain.MarketTypeLinearPerp:
		r.pollPerpSymbol(ctx, wg, exName, ad, desc.BaseAsset, pollCfg, nowMs, bookStreamed)
	default:
		wg.Done()
	}
}

func (r *Runner) pollCollateral(ctx context.Context, wg *sync.WaitGroup, ad adapter.ExchangeAdapter) {
	defer wg.Done()
	if col, err := ad.FetchCollateralRatio(ctx); err == nil && col != nil {
		r.Store.UpdateCollateral(col)
		_ = r.Publisher.UpdateCollateralSnapshot(ctx, col)
	}
}

func (r *Runner) pollSpotSymbol(ctx context.Context, wg *sync.WaitGroup, ad adapter.ExchangeAdapter, base string) {
	defer wg.Done()
	sym, err := domain.NewCanonSymbol(base, domain.MarketTypeSpot)
	if err != nil {
		return
	}
	if book, err := ad.FetchOrderBook(ctx, sym); err == nil && book != nil {
		r.Store.UpdateOrderBook(book)
	}
}

func (r *Runner) pollPerpSymbol(ctx context.Context, wg *sync.WaitGroup, exName string, ad adapter.ExchangeAdapter, base string, pollCfg domain.PollingConfig, nowMs int64, bookStreamed bool) {
	defer wg.Done()
	sym, err := domain.NewCanonSymbol(base, domain.MarketTypeLinearPerp)
	if err != nil {
		return
	}
	if !bookStreamed {
		if book, err := ad.FetchOrderBook(ctx, sym); err == nil && book != nil {
			r.Store.UpdateOrderBook(book)
		}
	}
	if r.shouldPollFunding(exName+":"+string(sym), sym, exName, pollCfg, nowMs) {
		if fund, err := ad.FetchFundingRate(ctx, sym); err == nil && fund != nil {
			r.Store.UpdateFunding(fund)
		}
	}
}

func (r *Runner) RunTick(ctx context.Context, nowMs int64) (int, error) {
	signals := r.Evaluator.EvaluateTick(nowMs)
	published, err := r.Publisher.PublishBatch(ctx, signals)
	_ = r.Publisher.RecordRejectionStats(ctx, r.Evaluator.DrainRejectionStats())
	return published, err
}

func main() {
	defaultScannerCfg := os.Getenv("SCANNER_CONFIG")
	if defaultScannerCfg == "" {
		defaultScannerCfg = "configs/scanner.base.yaml"
	}
	defaultExchangesCfg := os.Getenv("EXCHANGES_CONFIG")
	if defaultExchangesCfg == "" {
		defaultExchangesCfg = "configs/exchanges.yaml"
	}

	scannerCfgPath := flag.String("scanner-config", defaultScannerCfg, "path to scanner.base.yaml")
	exchangesCfgPath := flag.String("exchanges-config", defaultExchangesCfg, "path to exchanges.yaml")
	dryRunFlag := flag.Bool("dry-run", false, "force dry-run/shadow mode override")
	onceFlag := flag.Bool("once", false, "run single tick and exit")
	flag.Parse()

	scannerCfg, err := domain.LoadScannerConfig(*scannerCfgPath)
	if err != nil {
		logJSON("error", "failed to load scanner config", map[string]any{"err": err.Error()})
		os.Exit(1)
	}
	if *dryRunFlag {
		scannerCfg.Engine.DryRun = true
	}

	exchangesCfg, err := domain.LoadExchangesConfig(*exchangesCfgPath)
	if err != nil {
		logJSON("error", "failed to load exchanges config", map[string]any{"err": err.Error()})
		os.Exit(1)
	}

	runner, err := NewRunner(scannerCfg, exchangesCfg, BuildDefaultRegistry(), nil)
	if err != nil {
		logJSON("error", "failed to initialize runner", map[string]any{"err": err.Error()})
		os.Exit(1)
	}

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	logJSON("info", "nafaz_arb v3.1 scanner started", map[string]any{
		"dry_run":   scannerCfg.Engine.DryRun,
		"exchanges": runner.Registry.Names(),
	})

	if *onceFlag {
		runner.PollOnce(ctx)
		pub, _ := runner.RunTick(ctx, time.Now().UnixMilli())
		logJSON("info", "single tick completed", map[string]any{"published_signals": pub})
		return
	}
	runner.DiscoverMarkets(ctx, true)
	runner.StartOrderBookStreams(ctx)

	ticker := time.NewTicker(time.Duration(scannerCfg.Engine.TickIntervalMs) * time.Millisecond)
	defer ticker.Stop()

	for {
		select {
		case <-ctx.Done():
			logJSON("info", "shutting down scanner gracefully", nil)
			return
		case t := <-ticker.C:
			runner.PollOnce(ctx)
			pub, _ := runner.RunTick(ctx, t.UnixMilli())
			logJSON("info", "tick evaluated", map[string]any{"published": pub})
		}
	}
}
