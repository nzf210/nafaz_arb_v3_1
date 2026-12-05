package directional

import "time"

const (
	OpportunityPoolKey = "directional:opportunities:active"
	UniverseSchemaVersion = "directional.universe.v1"
	CandidateChannel   = "directional:candidates"
	CandidateKeyPrefix = "directional:candidate:"
	SchemaVersion      = "directional.v1"
	MaxOpportunityPoolBytes = 8 << 20
	MaxOpportunityPoolEntries = 1000
)

type Candle struct {
	TimestampMs int64   `json:"timestamp_ms"`
	Open        float64 `json:"open"`
	High        float64 `json:"high"`
	Low         float64 `json:"low"`
	Close       float64 `json:"close"`
	Volume      float64 `json:"volume"`
	Closed      bool    `json:"closed"`
}

type MarketData struct {
	SnapshotTimestampMs int64              `json:"snapshot_timestamp_ms"`
	Candles             map[string][]Candle `json:"candles"`
}

type UniverseSnapshot struct {
	SchemaVersion string                    `json:"schema_version"`
	Version       int64                     `json:"version"`
	GeneratedAtMs int64                     `json:"generated_at_ms"`
	Status        string                    `json:"status"`
	MarketCount   int                       `json:"market_count"`
	Assets        map[string][]Opportunity `json:"assets"`
}

type Opportunity struct {
	SchemaVersion string `json:"schema_version"`
	OpportunityID string     `json:"opportunity_id"`
	Exchange      string     `json:"exchange"`
	Symbol        string     `json:"symbol"`
	MarketType    string     `json:"market_type"`
	HedgeStatus   string     `json:"hedge_status,omitempty"`
	HedgeReason   string     `json:"hedge_reason,omitempty"`
	EligibleVenueCount int `json:"eligible_venue_count"`
	EligibleExchanges []string `json:"eligible_exchanges"`
	MarketData    MarketData `json:"market_data"`
}

type Config struct {
	EMAFastPeriod          int
	EMASlowPeriod          int
	StructureLookback      int
	VolumeLookback         int
	MaxCandleStaleness     time.Duration
	MaxSnapshotStaleness   time.Duration
	CandidateTTL           time.Duration
	MaxCandleGapIntervals  float64
}

func DefaultConfig() Config {
	return Config{
		EMAFastPeriod: 20, EMASlowPeriod: 50,
		StructureLookback: 20, VolumeLookback: 20,
		MaxCandleStaleness: 0,
		MaxSnapshotStaleness: 90 * time.Second,
		CandidateTTL: 20 * time.Minute,
		MaxCandleGapIntervals: 2.0,
	}
}

type Candidate struct {
	SchemaVersion    string  `json:"schema_version"`
	Stage            string  `json:"stage"`
	RequiresPythonValidation bool `json:"requires_python_validation"`
	ScreeningEMAFastPeriod int `json:"screening_ema_fast_period"`
	ScreeningEMASlowPeriod int `json:"screening_ema_slow_period"`
	CandidateID      string  `json:"candidate_id"`
	OpportunityID    string  `json:"opportunity_id"`
	Exchange         string  `json:"exchange"`
	Symbol           string  `json:"symbol"`
	MarketType       string  `json:"market_type"`
	Action           string  `json:"action"`
	Regime           string  `json:"regime"`
	Reason           string  `json:"reason"`
	ReferencePrice   float64 `json:"reference_price"`
	SignalTimestampMs int64  `json:"signal_timestamp_ms"`
	GeneratedAtMs    int64   `json:"generated_at_ms"`
	ExpiresAtMs      int64   `json:"expires_at_ms"`
	HedgeStatus      string  `json:"hedge_status,omitempty"`
	HedgeReason      string  `json:"hedge_reason,omitempty"`
}
