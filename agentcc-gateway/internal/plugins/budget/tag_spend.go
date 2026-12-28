package budget

import (
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
)

// TagSpend is what one tag budget of an organization counted in its current
// period, as LevelSpend says it of a level: the larger of what the requests with
// its tag cost (LevelRequestTag) and what those with metadata "tag:<name>" cost
// (levelTag). The first form was counted before the second one was, so within a
// period its counter can be the larger one; their sum would count requests twice.
//
// Without a shared ledger a gateway counts in its own memory, from its start on.
// Nobody knows what was spent before that, so when it started inside the period,
// known is false, and since says from when it counts.
func (p *Plugin) TagSpend(orgID, key, period string) (usd float64, known bool, since time.Time) {
	if p.redisBudget == nil {
		if start := budgetpkg.PeriodStart(period, p.clock()); p.countsSince.After(start) {
			return 0, false, p.countsSince
		}
	}
	first, known := p.LevelSpend(orgID, levelTag, key, period)
	if !known {
		return 0, false, time.Time{}
	}
	usd, known = p.LevelSpend(orgID, LevelRequestTag, key, period)
	if !known {
		return 0, false, time.Time{}
	}
	return max(first, usd), true, time.Time{}
}
