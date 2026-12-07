package engine

import (
	"nafaz_arb/internal/domain"
)

// filterLiquidBaseAssets drops bases whose weakest reported venue volume is
// below minVolumeUSDT before route matching, keeping the Directional target
// set within MaxOpportunityPoolEntries when one venue lists many illiquid
// pairs. Bases with no reported volume at all are retained (fail-open to
// preserve the pre-volume-data universe).
func filterLiquidBaseAssets(
	snapshot map[string]map[domain.CanonSymbol]domain.MarketDescriptor,
	healthyEx []ExchangeMeta,
	bases []string,
	minVolumeUSDT float64,
) []string {
	if minVolumeUSDT <= 0 || len(bases) == 0 {
		return bases
	}
	anyVolReported := false
	minVol := make(map[string]float64, len(bases))
	for _, ex := range healthyEx {
		for _, d := range snapshot[ex.Name] {
			if d.Volume24hUSDT <= 0 {
				continue
			}
			anyVolReported = true
			if prev, ok := minVol[d.BaseAsset]; !ok || d.Volume24hUSDT < prev {
				minVol[d.BaseAsset] = d.Volume24hUSDT
			}
		}
	}
	if !anyVolReported {
		return bases
	}
	out := make([]string, 0, len(bases))
	for _, b := range bases {
		if vol, ok := minVol[b]; !ok || vol >= minVolumeUSDT {
			out = append(out, b)
		}
	}
	return out
}
