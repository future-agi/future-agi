package tenant

import (
	"math"
	"sort"
)

// DefaultWarnThreshold is the warning threshold of a budget config that sets
// no valid one.
const DefaultWarnThreshold = 0.8

// MaxWarnThresholds caps how many warning thresholds a budget config uses.
const MaxWarnThresholds = 5

// NormalizedWarnThresholds returns the fractions of a limit at which a per-org
// budget warns, ascending: the union of the legacy single WarnThreshold and
// the WarnThresholds list. A value counts only when it is a finite number
// strictly between 0 and 1; equal values count once; only the lowest
// MaxWarnThresholds are kept. With no valid value it returns
// [DefaultWarnThreshold], as the single threshold did before.
func (b *BudgetsConfig) NormalizedWarnThresholds() []float64 {
	if b == nil {
		return []float64{DefaultWarnThreshold}
	}
	candidates := make([]float64, 0, 1+len(b.WarnThresholds))
	candidates = append(candidates, b.WarnThreshold)
	candidates = append(candidates, b.WarnThresholds...)

	seen := make(map[int64]struct{}, len(candidates))
	out := make([]float64, 0, len(candidates))
	for _, t := range candidates {
		if math.IsNaN(t) || math.IsInf(t, 0) || t <= 0 || t >= 1 {
			continue
		}
		// 0.8 and 0.8000000001 are one threshold: a percentage pushed as a
		// fraction can pick up float noise on the way.
		key := int64(math.Round(t * 1e6))
		if _, dup := seen[key]; dup {
			continue
		}
		seen[key] = struct{}{}
		out = append(out, t)
	}
	if len(out) == 0 {
		return []float64{DefaultWarnThreshold}
	}
	sort.Float64s(out)
	if len(out) > MaxWarnThresholds {
		out = out[:MaxWarnThresholds]
	}
	return out
}
