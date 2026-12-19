package mexc

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strconv"
	"strings"
	"sync"
	"time"

	"nafaz_arb/internal/adapter"
	"nafaz_arb/internal/adapter/resilience"
	"nafaz_arb/internal/domain"
)

type Adapter struct {
	cfg            domain.ExchangeConfig
	client         *resilience.Client
	contractSizeMu sync.RWMutex
	contractSize   map[string]float64
	volMu          sync.RWMutex
	volCache       map[string]cachedVol
}

type cachedVol struct {
	vol   float64
	expMs int64
}

func NewAdapter(cfg domain.ExchangeConfig) (adapter.ExchangeAdapter, error) {
	if strings.TrimSpace(cfg.BaseURL) == "" {
		return nil, errors.New("mexc base_url is required")
	}
	return &Adapter{
		cfg:          cfg,
		client:       resilience.NewClientFromExchangeConfig(cfg, "mexc"),
		contractSize: make(map[string]float64),
		volCache:     make(map[string]cachedVol),
	}, nil
}

func (a *Adapter) Name() string {
	return "mexc"
}

func (a *Adapter) Capabilities() adapter.Capabilities {
	return adapter.Capabilities{
		HasSpot:           true,
		HasPerp:           true,
		HasCollateralInfo: false,
		UnifiedMargin:     a.cfg.UnifiedMargin,
	}
}

func (a *Adapter) Client() *resilience.Client {
	return a.client
}

const (
	mexcPerpSuffix = "_USDT"
	mexcSpotSuffix = "USDT"
)

func (a *Adapter) NormalizeSymbol(raw string, marketType domain.MarketType) (domain.CanonSymbol, error) {
	s := strings.ToUpper(strings.TrimSpace(raw))
	switch marketType {
	case domain.MarketTypeLinearPerp:
		if strings.HasSuffix(s, mexcPerpSuffix) {
			base := strings.TrimSuffix(s, mexcPerpSuffix)
			return domain.NormalizeMarketSymbol(base, domain.QuoteAssetUSDT, domain.MarketTypeLinearPerp)
		}
		return "", fmt.Errorf("mexc: unsupported linear_perp raw symbol %q", raw)
	case domain.MarketTypeSpot:
		if strings.HasSuffix(s, mexcSpotSuffix) && !strings.HasSuffix(s, mexcPerpSuffix) {
			base := strings.TrimSuffix(s, mexcSpotSuffix)
			return domain.NormalizeMarketSymbol(base, domain.QuoteAssetUSDT, domain.MarketTypeSpot)
		}
		return "", fmt.Errorf("mexc: unsupported spot raw symbol %q", raw)
	default:
		return "", fmt.Errorf("mexc: unsupported market type %q", marketType)
	}
}

func (a *Adapter) ToRawSymbol(canon domain.CanonSymbol) string {
	mt, err := canon.MarketType()
	if err != nil {
		return ""
	}
	base := canon.BaseAsset()
	if base == "" {
		return ""
	}
	if mt == domain.MarketTypeLinearPerp {
		return base + "_USDT"
	}
	return base + "USDT"
}


func (a *Adapter) FetchOHLCV(ctx context.Context, symbol domain.CanonSymbol, timeframe string, limit int) ([]domain.OHLCVCandle, error) {
	if limit<2||limit>1000{return nil,fmt.Errorf("mexc: OHLCV limit must be in [2,1000]")}
	mt,err:=symbol.MarketType();if err!=nil{return nil,err}
	interval:=map[string]string{"1d":"Day1","4h":"Hour4","1h":"Min60","15m":"Min15","5m":"Min5"}[timeframe]
	if interval==""{return nil,fmt.Errorf("mexc: unsupported timeframe %q",timeframe)}
	raw:=a.ToRawSymbol(symbol)
	var body []byte
	if mt==domain.MarketTypeSpot {
		spotInterval:=map[string]string{"1d":"1d","4h":"4h","1h":"60m","15m":"15m","5m":"5m"}[timeframe]
		url:=strings.TrimRight(a.cfg.BaseURL,"/")+"/api/v3/klines?symbol="+raw+"&interval="+spotInterval+"&limit="+strconv.Itoa(limit)
		body,_,err=a.client.GetJSON(ctx,url)
	} else {
		end:=time.Now().Unix()
		start:=end-int64(limit)*int64(map[string]time.Duration{"1d":24*time.Hour,"4h":4*time.Hour,"1h":time.Hour,"15m":15*time.Minute,"5m":5*time.Minute}[timeframe]/time.Second)
		url:=strings.TrimRight(a.cfg.BaseURL,"/")+"/api/v1/contract/kline/"+raw+"?interval="+interval+"&start="+strconv.FormatInt(start,10)+"&end="+strconv.FormatInt(end,10)
		body,_,err=a.client.GetJSON(ctx,url)
	}
	if err!=nil{return nil,err}
	type row []json.RawMessage
	out:=make([]domain.OHLCVCandle,0,limit)
	if mt==domain.MarketTypeSpot {
		var rows []row
		if err:=json.Unmarshal(body,&rows);err!=nil{return nil,fmt.Errorf("mexc: decode spot OHLCV: %w",err)}
		duration:=map[string]time.Duration{"1d":24*time.Hour,"4h":4*time.Hour,"1h":time.Hour,"15m":15*time.Minute,"5m":5*time.Minute}[timeframe]
		now:=time.Now().UnixMilli()
		for _,r:=range rows { if len(r)<6{return nil,fmt.Errorf("mexc: malformed spot candle")}
			var vals [6]float64; for i:=0;i<6;i++{parsed,parseErr:=strconv.ParseFloat(strings.Trim(string(r[i]), `"`),64);if parseErr!=nil{return nil,fmt.Errorf("mexc: invalid spot candle field: %w",parseErr)};vals[i]=parsed}
			ts:=int64(vals[0]); if ts<10_000_000_000{ts*=1000}
			out=append(out,domain.OHLCVCandle{TimestampMs:ts,Open:vals[1],High:vals[2],Low:vals[3],Close:vals[4],Volume:vals[5],Closed:now>=ts+duration.Milliseconds()})
		}
		return out,nil
	}
	var contract struct { Success bool `json:"success"`; Data struct { Time []int64 `json:"time"`; Open []float64 `json:"open"`; High []float64 `json:"high"`; Low []float64 `json:"low"`; Close []float64 `json:"close"`; Vol []float64 `json:"vol"` } `json:"data"` }
	if err:=json.Unmarshal(body,&contract);err!=nil{return nil,fmt.Errorf("mexc: decode contract OHLCV: %w",err)}
	n:=len(contract.Data.Time); if len(contract.Data.Open)!=n||len(contract.Data.High)!=n||len(contract.Data.Low)!=n||len(contract.Data.Close)!=n||len(contract.Data.Vol)!=n{return nil,fmt.Errorf("mexc: inconsistent contract OHLCV arrays")}
	duration:=map[string]time.Duration{"1d":24*time.Hour,"4h":4*time.Hour,"1h":time.Hour,"15m":15*time.Minute,"5m":5*time.Minute}[timeframe]
	now:=time.Now().UnixMilli()
	for i:=0;i<n;i++{ts:=contract.Data.Time[i];if ts<10_000_000_000{ts*=1000};out=append(out,domain.OHLCVCandle{TimestampMs:ts,Open:contract.Data.Open[i],High:contract.Data.High[i],Low:contract.Data.Low[i],Close:contract.Data.Close[i],Volume:contract.Data.Vol[i],Closed:now>=ts+duration.Milliseconds()})}
	return out,nil
}

func (a *Adapter) FetchOrderBook(ctx context.Context, symbol domain.CanonSymbol) (*domain.OrderBookSnapshot, error) {
	mt, err := symbol.MarketType()
	if err != nil {
		return nil, err
	}
	rawSym := a.ToRawSymbol(symbol)
	path := "/api/v3/depth?symbol=" + rawSym + "&limit=20"
	if mt == domain.MarketTypeLinearPerp {
		path = "/api/v1/contract/depth/" + rawSym + "?limit=20"
	}
	url := strings.TrimRight(a.cfg.BaseURL, "/") + path
	body, _, err := a.client.GetJSON(ctx, url)
	if err != nil {
		return nil, err
	}
	if snap := a.tryParseContractBook(ctx, body, symbol, rawSym, mt); snap != nil {
		return snap, nil
	}
	if snap, ok, err := a.tryParseSpotBook(ctx, body, symbol, rawSym, mt); ok || err != nil {
		return snap, err
	}
	return a.parseDirectBook(body, symbol, rawSym, mt)
}

func (a *Adapter) tryParseContractBook(
	ctx context.Context, body []byte, symbol domain.CanonSymbol, rawSym string, mt domain.MarketType,
) *domain.OrderBookSnapshot {
	var contractResp struct {
		Data struct {
			Asks      [][]float64 `json:"asks"`
			Bids      [][]float64 `json:"bids"`
			Timestamp int64       `json:"timestamp"`
			Volume24h float64     `json:"volume24h"`
		} `json:"data"`
	}
	if err := json.Unmarshal(body, &contractResp); err != nil || (len(contractResp.Data.Bids) == 0 && len(contractResp.Data.Asks) == 0) {
		return nil
	}
	ts := contractResp.Data.Timestamp
	if ts <= 0 {
		ts = time.Now().UnixMilli()
	}
	vol := contractResp.Data.Volume24h
	if vol <= 0 {
		vol = a.fetchTickerVolume24h(ctx, rawSym, mt)
	}
	mult := a.contractMultiplier(ctx, rawSym)
	return &domain.OrderBookSnapshot{
		Exchange:      a.Name(),
		CanonSymbol:   symbol,
		RawSymbol:     rawSym,
		MarketType:    mt,
		Bids:          parseFloatLevels(contractResp.Data.Bids, mult),
		Asks:          parseFloatLevels(contractResp.Data.Asks, mult),
		Volume24hUSDT: vol,
		TimestampMs:   ts,
	}
}

func (a *Adapter) tryParseSpotBook(
	ctx context.Context, body []byte, symbol domain.CanonSymbol, rawSym string, mt domain.MarketType,
) (*domain.OrderBookSnapshot, bool, error) {
	var spotResp struct {
		Bids      [][]string `json:"bids"`
		Asks      [][]string `json:"asks"`
		Timestamp int64      `json:"timestamp"`
		Volume24h float64    `json:"volume_24h_usdt"`
	}
	if err := json.Unmarshal(body, &spotResp); err != nil || (len(spotResp.Bids) == 0 && len(spotResp.Asks) == 0) {
		return nil, false, nil
	}
	bids, err := parseStringLevels(spotResp.Bids)
	if err != nil {
		return nil, true, err
	}
	asks, err := parseStringLevels(spotResp.Asks)
	if err != nil {
		return nil, true, err
	}
	ts := spotResp.Timestamp
	if ts <= 0 {
		ts = time.Now().UnixMilli()
	}
	vol := spotResp.Volume24h
	if vol <= 0 {
		vol = a.fetchTickerVolume24h(ctx, rawSym, mt)
	}
	return &domain.OrderBookSnapshot{
		Exchange:      a.Name(),
		CanonSymbol:   symbol,
		RawSymbol:     rawSym,
		MarketType:    mt,
		Bids:          bids,
		Asks:          asks,
		Volume24hUSDT: vol,
		TimestampMs:   ts,
	}, true, nil
}

func (a *Adapter) parseDirectBook(
	body []byte, symbol domain.CanonSymbol, rawSym string, mt domain.MarketType,
) (*domain.OrderBookSnapshot, error) {
	var direct domain.OrderBookSnapshot
	if err := json.Unmarshal(body, &direct); err != nil {
		return nil, fmt.Errorf("mexc: failed to decode orderbook: %w", err)
	}
	if direct.Exchange == "" {
		direct.Exchange = a.Name()
	}
	if direct.CanonSymbol == "" {
		direct.CanonSymbol = symbol
	}
	if direct.RawSymbol == "" {
		direct.RawSymbol = rawSym
	}
	if direct.MarketType == "" {
		direct.MarketType = mt
	}
	if direct.TimestampMs <= 0 {
		direct.TimestampMs = time.Now().UnixMilli()
	}
	return &direct, nil
}

func (a *Adapter) FetchFundingRate(ctx context.Context, symbol domain.CanonSymbol) (*domain.FundingSnapshot, error) {
	mt, err := symbol.MarketType()
	if err != nil {
		return nil, err
	}
	if mt != domain.MarketTypeLinearPerp {
		return nil, fmt.Errorf("mexc: funding rate only valid for linear_perp, got %s", symbol)
	}
	rawSym := a.ToRawSymbol(symbol)
	url := strings.TrimRight(a.cfg.BaseURL, "/") + "/api/v1/contract/funding_rate/" + rawSym
	body, _, err := a.client.GetJSON(ctx, url)
	if err != nil {
		return nil, err
	}

	var v1 struct {
		Success bool `json:"success"`
		Data    struct {
			Symbol         string  `json:"symbol"`
			FundingRate    float64 `json:"fundingRate"`
			NextSettleTime int64   `json:"nextSettleTime"`
			CollectCycle   int     `json:"collectCycle"`
			Timestamp      int64   `json:"timestamp"`
		} `json:"data"`
	}
	if err := json.Unmarshal(body, &v1); err == nil && (v1.Success || v1.Data.Symbol != "" || v1.Data.CollectCycle != 0) {
		ts := v1.Data.Timestamp
		if ts <= 0 {
			ts = time.Now().UnixMilli()
		}
		snap := &domain.FundingSnapshot{
			Exchange:         a.Name(),
			CanonSymbol:      symbol,
			RawSymbol:        rawSym,
			FundingRate:      v1.Data.FundingRate,
			IntervalHours:    v1.Data.CollectCycle,
			NextSettlementMs: v1.Data.NextSettleTime,
			TimestampMs:      ts,
		}
		if err := snap.Validate(); err != nil {
			return nil, fmt.Errorf("mexc: %w", err)
		}
		return snap, nil
	}

	var direct domain.FundingSnapshot
	if err := json.Unmarshal(body, &direct); err != nil {
		return nil, fmt.Errorf("mexc: failed to decode funding rate: %w", err)
	}
	if direct.Exchange == "" {
		direct.Exchange = a.Name()
	}
	if direct.CanonSymbol == "" {
		direct.CanonSymbol = symbol
	}
	if direct.RawSymbol == "" {
		direct.RawSymbol = rawSym
	}
	if direct.TimestampMs <= 0 {
		direct.TimestampMs = time.Now().UnixMilli()
	}
	if err := direct.Validate(); err != nil {
		return nil, fmt.Errorf("mexc: %w", err)
	}
	return &direct, nil
}

func (a *Adapter) FetchCollateralRatio(ctx context.Context) (*domain.CollateralSnapshot, error) {
	return &domain.CollateralSnapshot{
		Exchange:    a.Name(),
		AssetRatios: map[string]float64{"USDT": 1.0},
		TimestampMs: time.Now().UnixMilli(),
	}, nil
}

func (a *Adapter) fetchTickerVolume24h(ctx context.Context, rawSym string, mt domain.MarketType) float64 {
	cacheKey := string(mt) + ":" + rawSym
	nowMs := time.Now().UnixMilli()
	a.volMu.RLock()
	if entry, ok := a.volCache[cacheKey]; ok && nowMs < entry.expMs {
		a.volMu.RUnlock()
		return entry.vol
	}
	a.volMu.RUnlock()

	var vol float64
	if mt == domain.MarketTypeLinearPerp {
		url := strings.TrimRight(a.cfg.BaseURL, "/") + "/api/v1/contract/ticker?symbol=" + rawSym
		body, _, err := a.client.GetJSON(ctx, url)
		if err != nil {
			return 0
		}
		var resp struct {
			Data struct {
				Amount24 float64 `json:"amount24"`
			} `json:"data"`
		}
		if err := json.Unmarshal(body, &resp); err == nil {
			vol = resp.Data.Amount24
		}
	} else {
		url := strings.TrimRight(a.cfg.BaseURL, "/") + "/api/v3/ticker/24hr?symbol=" + rawSym
		body, _, err := a.client.GetJSON(ctx, url)
		if err != nil {
			return 0
		}
		var resp struct {
			QuoteVolume string `json:"quoteVolume"`
		}
		if err := json.Unmarshal(body, &resp); err == nil {
			vol, _ = strconv.ParseFloat(resp.QuoteVolume, 64)
		}
	}
	if vol > 0 {
		a.volMu.Lock()
		a.volCache[cacheKey] = cachedVol{vol: vol, expMs: nowMs + 60_000}
		a.volMu.Unlock()
	}
	return vol
}

func (a *Adapter) contractMultiplier(ctx context.Context, rawSym string) float64 {
	a.contractSizeMu.RLock()
	val, ok := a.contractSize[rawSym]
	a.contractSizeMu.RUnlock()
	if ok && val > 0 {
		return val
	}
	url := strings.TrimRight(a.cfg.BaseURL, "/") + "/api/v1/contract/detail?symbol=" + rawSym
	body, _, err := a.client.GetJSON(ctx, url)
	if err == nil {
		var resp struct {
			Data struct {
				ContractSize float64 `json:"contractSize"`
			} `json:"data"`
		}
		if json.Unmarshal(body, &resp) == nil && resp.Data.ContractSize > 0 {
			a.contractSizeMu.Lock()
			a.contractSize[rawSym] = resp.Data.ContractSize
			a.contractSizeMu.Unlock()
			return resp.Data.ContractSize
		}
	}
	return 1.0
}

func parseFloatLevels(raw [][]float64, mult float64) []domain.OrderBookLevel {
	if mult <= 0 {
		mult = 1.0
	}
	levels := make([]domain.OrderBookLevel, 0, len(raw))
	for _, entry := range raw {
		if len(entry) < 2 {
			continue
		}
		levels = append(levels, domain.OrderBookLevel{Price: entry[0], Quantity: entry[1] * mult})
	}
	return levels
}

func parseStringLevels(raw [][]string) ([]domain.OrderBookLevel, error) {
	levels := make([]domain.OrderBookLevel, 0, len(raw))
	for _, entry := range raw {
		if len(entry) < 2 {
			continue
		}
		p, err := strconv.ParseFloat(entry[0], 64)
		if err != nil {
			return nil, err
		}
		q, err := strconv.ParseFloat(entry[1], 64)
		if err != nil {
			return nil, err
		}
		levels = append(levels, domain.OrderBookLevel{Price: p, Quantity: q})
	}
	return levels, nil
}
