package budget

import (
	"sync"
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// firedThresholdKey names one warning threshold of one budget scope in one
// period, at one limit. A changed limit is a new budget, so its thresholds
// can fire again in the same period.
type firedThresholdKey struct {
	orgID, level, key, period string
	periodStart               int64 // unix seconds; 0-time for "total"
	thresholdMicros           int64 // threshold * 1e6
	limitMicros               int64
}

// firedThresholds remembers which warning thresholds already fired in their
// period. The spend counters cannot: a config change drops an org's local
// counters (InvalidateOrg), and without Redis they restart at zero, so spend
// rebuilding past a line would report the same crossing again. These markers
// are kept across that, and dropped once their period has ended.
type firedThresholds struct {
	mu    sync.Mutex
	fired map[firedThresholdKey]struct{}
}

// markOnce records a crossing and reports whether it is the first one for
// its key; a repeat returns false and should not be reported.
func (f *firedThresholds) markOnce(k firedThresholdKey, now time.Time) bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.fired == nil {
		f.fired = make(map[firedThresholdKey]struct{})
	}
	if _, dup := f.fired[k]; dup {
		return false
	}
	// Crossings are rare (at most one per threshold per scope per period),
	// so sweeping ended periods here keeps the set small at little cost.
	for old := range f.fired {
		if budgetpkg.PeriodStart(old.period, now).Unix() != old.periodStart {
			delete(f.fired, old)
		}
	}
	f.fired[k] = struct{}{}
	return true
}

// firstCrossings returns the thresholds among crossed that have not fired
// yet for this scope, period and limit, and marks them as fired.
func (p *Plugin) firstCrossings(orgID, level, key, period string, limit float64, crossed []float64, now time.Time) []float64 {
	if len(crossed) == 0 {
		return nil
	}
	start := budgetpkg.PeriodStart(period, now).Unix()
	limitMicros := models.SpendMicros(limit)
	var out []float64
	for _, t := range crossed {
		k := firedThresholdKey{
			orgID:           orgID,
			level:           level,
			key:             key,
			period:          period,
			periodStart:     start,
			thresholdMicros: models.SpendMicros(t),
			limitMicros:     limitMicros,
		}
		if p.fired.markOnce(k, now) {
			out = append(out, t)
		}
	}
	return out
}
