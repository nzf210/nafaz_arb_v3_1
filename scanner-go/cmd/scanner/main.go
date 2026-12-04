package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"os/signal"
	"sync"
	"syscall"
	"time"

	"nafaz_arb/internal/adapter"
	"nafaz_arb/internal/adapter/bybit"
	"nafaz_arb/internal/adapter/mexc"
	"nafaz_arb/internal/adapter/okx"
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

func BuildDefaultRegistry() *adapter.Registry {
	reg := adapter.NewRegistry()
	reg.Register("okx", okx.NewAdapter)
	reg.Register("bybit", bybit.NewAdapter)
	reg.Register("mexc", mexc.NewAdapter)
	return reg
}

const maxPollBasesPerTick = 8

// Polling needs its own budget: the evaluation tick is not an HTTP deadline.
const defaultPollTimeout = 8 * time.Second

func pollTimeoutForTick(tickIntervalMs int) time.Duration {
	minimum := defaultPollTimeout
	if tickIntervalMs <= 0 {
		return minimum
	}
	configuredFloor := 5 * time.Duration(tickIntervalMs) * time.Millisecond
	if configuredFloor > minimum {
		return configuredFloor
	}
	return minimum
}

type exchangePollStats struct {
	MatchedTargets           int            `json:"matched_targets"`
	SelectedTargets          int            `json:"selected_targets"`
	ScheduledTargets         int            `json:"scheduled_targets"`
	SkippedInFlight          int            `json:"skipped_in_flight"`
	CancelledBeforeStart     int            `json:"cancelled_before_start"`
	BookRequests             int            `json:"book_requests"`
	BookSuccess              int            `json:"book_success"`
	BookErrors               int            `json:"book_errors"`
	BookErrorReasons         map[string]int `json:"book_error_reasons,omitempty"`
	BookLatencyTotalMs       int64          `json:"book_latency_total_ms"`
	BookLatencyMaxMs         int64          `json:"book_latency_max_ms"`
	FundingRequests          int            `json:"funding_requests"`
	FundingSuccess           int            `json:"funding_success"`
	FundingErrors            int            `json:"funding_errors"`
	FundingErrorReasons      map[string]int `json:"funding_error_reasons,omitempty"`
	FundingLatencyTotalMs    int64          `json:"funding_latency_total_ms"`
	FundingLatencyMaxMs      int64          `json:"funding_latency_max_ms"`
	CollateralRequests       int            `json:"collateral_requests"`
	CollateralSuccess        int            `json:"collateral_success"`
	CollateralErrors         int            `json:"collateral_errors"`
	CollateralErrorReasons   map[string]int `json:"collateral_error_reasons,omitempty"`
	CollateralLatencyTotalMs int64          `json:"collateral_latency_total_ms"`
	CollateralLatencyMaxMs   int64          `json:"collateral_latency_max_ms"`
}

type Runner struct {
	ScannerCfg          *domain.ScannerConfig
	ExchangesCfg        *domain.ExchangesConfig
	Registry            *adapter.Registry
	Adapters            map[string]adapter.ExchangeAdapter
	MarketRegistry      *engine.MarketRegistry
	Store               *engine.StateStore
	Evaluator           *engine.MatrixEvaluator
	Publisher           *sink.SignalPublisher
	pollMu              sync.Mutex
	batchCursor         int
	lastDiscoveryPollMs map[string]int64
	lastFundingPollMs   map[string]int64
	lastCollatPollMs    map[string]int64
	inFlightTasks       map[string]struct{}
	pollStatsMu         sync.Mutex
	pollStats           map[string]*exchangePollStats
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

	if kv == nil {
		if scannerCfg.Engine.DryRun {
			kv = sink.NewMemoryKVStore()
		} else {
			kv = sink.NewRESPClient(scannerCfg.Engine.RedisAddr, 2*time.Second)
		}
	}

	pub := sink.NewSignalPublisher(kv, scannerCfg.Engine)
	_ = pub.ResetRejectionStats(context.Background())

	return &Runner{
		ScannerCfg:          scannerCfg,
		ExchangesCfg:        exchangesCfg,
		Registry:            reg,
		Adapters:            adapters,
		MarketRegistry:      marketReg,
		Store:               store,
		Evaluator:           engine.NewMatrixEvaluator(scannerCfg, store),
		Publisher:           pub,
		lastDiscoveryPollMs: make(map[string]int64),
		lastFundingPollMs:   make(map[string]int64),
		lastCollatPollMs:    make(map[string]int64),
		inFlightTasks:       make(map[string]struct{}),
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

func (r *Runner) resetPollStats() {
	r.pollStatsMu.Lock()
	r.pollStats = make(map[string]*exchangePollStats)
	r.pollStatsMu.Unlock()
}

func (r *Runner) updatePollStats(exchange string, update func(*exchangePollStats)) {
	r.pollStatsMu.Lock()
	defer r.pollStatsMu.Unlock()
	if r.pollStats == nil {
		r.pollStats = make(map[string]*exchangePollStats)
	}
	stats := r.pollStats[exchange]
	if stats == nil {
		stats = &exchangePollStats{}
		r.pollStats[exchange] = stats
	}
	update(stats)
}

func (r *Runner) pollStatsSnapshot() map[string]exchangePollStats {
	r.pollStatsMu.Lock()
	defer r.pollStatsMu.Unlock()
	out := make(map[string]exchangePollStats, len(r.pollStats))
	for exchange, stats := range r.pollStats {
		out[exchange] = *stats
	}
	return out
}

func (r *Runner) recordPollFetch(exchange, kind string, started time.Time, success bool, fetchErr error) {
	elapsed := time.Since(started).Milliseconds()
	r.updatePollStats(exchange, func(stats *exchangePollStats) {
		var requests, successes, failures *int
		var totalMs, maxMs *int64
		var errorReasons *map[string]int
		switch kind {
		case "book":
			requests, successes, failures = &stats.BookRequests, &stats.BookSuccess, &stats.BookErrors
			totalMs, maxMs = &stats.BookLatencyTotalMs, &stats.BookLatencyMaxMs
			errorReasons = &stats.BookErrorReasons
		case "funding":
			requests, successes, failures = &stats.FundingRequests, &stats.FundingSuccess, &stats.FundingErrors
			totalMs, maxMs = &stats.FundingLatencyTotalMs, &stats.FundingLatencyMaxMs
			errorReasons = &stats.FundingErrorReasons
		case "collateral":
			requests, successes, failures = &stats.CollateralRequests, &stats.CollateralSuccess, &stats.CollateralErrors
			totalMs, maxMs = &stats.CollateralLatencyTotalMs, &stats.CollateralLatencyMaxMs
			errorReasons = &stats.CollateralErrorReasons
		default:
			return
		}
		(*requests)++
		if success {
			(*successes)++
		} else {
			(*failures)++
			reason := classifyPollFetchError(fetchErr, success)
			if *errorReasons == nil {
				*errorReasons = make(map[string]int)
			}
			(*errorReasons)[reason]++
		}
		*totalMs += elapsed
		if elapsed > *maxMs {
			*maxMs = elapsed
		}
	})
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
	return r.MarketRegistry.MatchUniverse(r.Store.AllExchanges(), r.ScannerCfg.RoutePolicies)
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
	r.resetPollStats()
	discoveryStarted := time.Now()
	r.DiscoverMarkets(ctx, false)
	discoveryDuration := time.Since(discoveryStarted)
	matchRes := r.MatchMarkets()

	r.pollMu.Lock()
	batchTargets, nextCursor := engine.SelectSynchronizedPollBatch(matchRes, r.minProfileVolume(), maxPollBasesPerTick, r.batchCursor)
	r.batchCursor = nextCursor
	r.pollMu.Unlock()

	pollTimeout := pollTimeoutForTick(r.ScannerCfg.Engine.TickIntervalMs)
	pollStarted := time.Now()
	pollCtx, cancel := context.WithTimeout(ctx, pollTimeout)
	defer cancel()

	selectedBases := make(map[string]struct{})
	for _, targets := range batchTargets {
		for _, target := range targets {
			selectedBases[target.BaseAsset] = struct{}{}
		}
	}

	var wg sync.WaitGroup
	for name, ad := range r.Adapters {
		fullTargets := matchRes.PollingTargets[name]
		r.Store.RetainExchangeMarkets(name, fullTargets)
		r.scheduleExchangePoll(pollCtx, &wg, name, ad, batchTargets[name], len(fullTargets))
	}
	wg.Wait()

	logJSON("info", "poll cycle completed", map[string]any{
		"matched_bases":          len(matchRes.MatchedBaseAssets),
		"selected_bases":         len(selectedBases),
		"discovery_duration_ms":  discoveryDuration.Milliseconds(),
		"poll_duration_ms":       time.Since(pollStarted).Milliseconds(),
		"poll_timeout_ms":        pollTimeout.Milliseconds(),
		"poll_deadline_exceeded": pollCtx.Err() == context.DeadlineExceeded,
		"exchanges":              r.pollStatsSnapshot(),
	})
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
	r.updatePollStats(name, func(stats *exchangePollStats) {
		stats.MatchedTargets = totalMatched
		stats.SelectedTargets = len(targets)
	})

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
			r.updatePollStats(name, func(stats *exchangePollStats) { stats.SkippedInFlight++ })
			continue
		}
		r.updatePollStats(name, func(stats *exchangePollStats) { stats.ScheduledTargets++ })
		wg.Add(1)
		go func(d domain.MarketDescriptor, key string) {
			defer r.releaseTask(key)
			select {
			case sem <- struct{}{}:
				defer func() { <-sem }()
			case <-ctx.Done():
				r.updatePollStats(name, func(stats *exchangePollStats) { stats.CancelledBeforeStart++ })
				wg.Done()
				return
			}
			r.pollTargetDescriptor(ctx, wg, name, ad, d, exCfg.Polling, nowMs)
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
) {
	switch desc.MarketType {
	case domain.MarketTypeSpot:
		r.pollSpotSymbol(ctx, wg, exName, ad, desc.BaseAsset)
	case domain.MarketTypeLinearPerp:
		r.pollPerpSymbol(ctx, wg, exName, ad, desc.BaseAsset, pollCfg, nowMs)
	default:
		wg.Done()
	}
}

func (r *Runner) pollCollateral(ctx context.Context, wg *sync.WaitGroup, ad adapter.ExchangeAdapter) {
	defer wg.Done()
	started := time.Now()
	col, err := ad.FetchCollateralRatio(ctx)
	r.recordPollFetch(ad.Name(), "collateral", started, err == nil && col != nil, err)
	if err == nil && col != nil {
		r.Store.UpdateCollateral(col)
		_ = r.Publisher.UpdateCollateralSnapshot(ctx, col)
	}
}

func (r *Runner) pollSpotSymbol(ctx context.Context, wg *sync.WaitGroup, exName string, ad adapter.ExchangeAdapter, base string) {
	defer wg.Done()
	sym, err := domain.NewCanonSymbol(base, domain.MarketTypeSpot)
	if err != nil {
		return
	}
	started := time.Now()
	book, err := ad.FetchOrderBook(ctx, sym)
	r.recordPollFetch(exName, "book", started, err == nil && book != nil, err)
	if err == nil && book != nil {
		r.Store.UpdateOrderBook(book)
	}
}

func (r *Runner) pollPerpSymbol(ctx context.Context, wg *sync.WaitGroup, exName string, ad adapter.ExchangeAdapter, base string, pollCfg domain.PollingConfig, nowMs int64) {
	defer wg.Done()
	sym, err := domain.NewCanonSymbol(base, domain.MarketTypeLinearPerp)
	if err != nil {
		return
	}
	var fetchWG sync.WaitGroup
	fetchWG.Add(1)
	go func() {
		defer fetchWG.Done()
		started := time.Now()
		book, fetchErr := ad.FetchOrderBook(ctx, sym)
		r.recordPollFetch(exName, "book", started, fetchErr == nil && book != nil, fetchErr)
		if fetchErr == nil && book != nil {
			r.Store.UpdateOrderBook(book)
		}
	}()

	if r.shouldPollFunding(exName+":"+string(sym), sym, exName, pollCfg, nowMs) {
		fetchWG.Add(1)
		go func() {
			defer fetchWG.Done()
			fundingStarted := time.Now()
			fund, fundingErr := ad.FetchFundingRate(ctx, sym)
			r.recordPollFetch(exName, "funding", fundingStarted, fundingErr == nil && fund != nil, fundingErr)
			if fundingErr == nil && fund != nil {
				r.Store.UpdateFunding(fund)
			}
		}()
	}
	fetchWG.Wait()
}

func (r *Runner) RunTick(ctx context.Context, nowMs int64) (int, error) {
	evalStart := time.Now()
	signals := r.Evaluator.EvaluateTick(nowMs)
	evalDur := time.Since(evalStart)

	pubStart := time.Now()
	published, err := r.Publisher.PublishBatch(ctx, signals)
	pubDur := time.Since(pubStart)

	statsStart := time.Now()
	_ = r.Publisher.RecordRejectionStats(ctx, r.Evaluator.DrainRejectionStats())
	statsDur := time.Since(statsStart)

	if evalDur > 500*time.Millisecond || pubDur > 500*time.Millisecond || statsDur > 500*time.Millisecond {
		logJSON("warn", "tick phase latency", map[string]any{
			"evaluate_ms":  evalDur.Milliseconds(),
			"publish_ms":   pubDur.Milliseconds(),
			"rejection_ms": statsDur.Milliseconds(),
			"signals":      len(signals),
		})
	}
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
		"dry_run":                  scannerCfg.Engine.DryRun,
		"tick_interval_ms":         scannerCfg.Engine.TickIntervalMs,
		"max_book_age_ms":          scannerCfg.Freshness.MaxBookAgeMs,
		"max_funding_age_sec":      scannerCfg.Freshness.MaxFundingAgeSec,
		"max_bases_per_poll_batch": maxPollBasesPerTick,
		"exchanges":                runner.Registry.Names(),
	})

	if *onceFlag {
		runner.PollOnce(ctx)
		pub, _ := runner.RunTick(ctx, time.Now().UnixMilli())
		logJSON("info", "single tick completed", map[string]any{"published_signals": pub})
		return
	}

	ticker := time.NewTicker(time.Duration(scannerCfg.Engine.TickIntervalMs) * time.Millisecond)
	defer ticker.Stop()

	for {
		select {
		case <-ctx.Done():
			logJSON("info", "shutting down scanner gracefully", nil)
			return
		case <-ticker.C:
			runner.PollOnce(ctx)
			// Evaluate with the current time: PollOnce takes seconds, so the
			// ticker fire time would make every signal expire before publish.
			pub, _ := runner.RunTick(ctx, time.Now().UnixMilli())
			logJSON("info", "tick evaluated", map[string]any{"published": pub})
		}
	}
}
