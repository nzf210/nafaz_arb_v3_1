package directional

import "time"

const (
	OpportunityPoolKey = "directional:opportunities:active"
	CandidateChannel   = "directional:candidates"
	CandidateKeyPrefix = "directional:candidate:"
	SchemaVersion      = "directional.v1"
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

type Opportunity struct {
	OpportunityID string     `json:"opportunity_id"`
	Exchange      string     `json:"exchange"`
	Symbol        string     `json:"symbol"`
	MarketType    string     `json:"market_type"`
	HedgeStatus   string     `json:"hedge_status,omitempty"`
	HedgeReason   string     `json:"hedge_reason,omitempty"`
	MarketData    MarketData `json:"market_data"`
}

type Config struct {
	EMAFastPeriod          int
	EMASlowPeriod          int
	StructureLookback      int
	VolumeLookback         int
	MinimumVolumeRatio     float64
	MaxCandleStaleness     time.Duration
	MaxSnapshotStaleness   time.Duration
	CandidateTTL           time.Duration
}

func DefaultConfig() Config {
	return Config{
		EMAFastPeriod: 20, EMASlowPeriod: 50,
		StructureLookback: 20, VolumeLookback: 20,
		MinimumVolumeRatio: 1.2,
		MaxCandleStaleness: 2 * time.Hour,
		MaxSnapshotStaleness: 30 * time.Second,
		CandidateTTL: 5 * time.Minute,
	}
}

type Candidate struct {
	SchemaVersion    string  `json:"schema_version"`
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
