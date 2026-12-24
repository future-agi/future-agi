package budget

import (
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// SeedDoubt raises an org's counters in memory to a summary that has the spend of
// logs in doubt (tenant.SpendSummary.Sure). The seed with the certain part comes
// after it. The counters in Redis never get that spend:
// other gateways count there too, and nothing lowers one.
func (p *Plugin) SeedDoubt(orgID string, summary *tenant.SpendSummary) {
	now := time.Now().UTC()
	if summary.Sure == nil || p.tenantStore == nil || !summary.CurrentAt(now) {
		return
	}
	all := summary.Orgs[orgID]
	if all.TotalSpend == summary.Sure.Orgs[orgID].TotalSpend {
		return
	}
	var budgets *tenant.BudgetsConfig
	if orgCfg := p.tenantStore.Get(orgID); orgCfg != nil {
		budgets = orgCfg.Budgets
	}
	hc := p.getOrgHierarchy(orgID)
	raise := func(level, key, period string, spend budgetpkg.Spend) {
		if budgetpkg.CanonicalPeriod(period) != budgetpkg.CanonicalPeriod(summary.Period) {
			return
		}
		bc := hc.getOrCreateCounter(level, key)
		bc.mu.Lock()
		defer bc.mu.Unlock()
		if bc.startSeed(period, now) {
			bc.doubts.Raise(&bc.totalSpend, bc.modelSpend, spend, summary.Doubt)
		}
	}
	raise("org", "", orgBudgetPeriod(budgets), budgetpkg.Spend{Total: all.TotalSpend, Models: all.PerModel})
	if budgets == nil {
		return
	}
	each := func(level string, levels map[string]*tenant.BudgetLevelConfig, spends map[string]float64) {
		for key, lc := range levels {
			if spend, ok := spends[key]; ok && lc != nil && lc.Limit > 0 {
				raise(level, key, restorePeriod(budgets, lc.Period), budgetpkg.Spend{Total: spend})
			}
		}
	}
	each("key", budgets.Keys, all.PerKey)
	each("user", budgets.Users, all.PerUser)
}

// LowerDoubt takes from each of the org's counters in memory what counts twice
// there since that seed (budgetpkg.Doubts.Lower).
func (p *Plugin) LowerDoubt(orgID string, seed uint64, twice func(level, key string) budgetpkg.Spend, last bool) {
	v, ok := p.orgCounters.Load(orgID)
	if !ok {
		return
	}
	h := v.(*orgHierarchyCounters)
	h.mu.Lock()
	defer h.mu.Unlock()
	lower := func(level, key string, bc *orgBudgetCounter) {
		if bc == nil {
			return
		}
		bc.mu.Lock()
		defer bc.mu.Unlock()
		bc.doubts.Lower(&bc.totalSpend, bc.modelSpend, seed, twice(level, key), last)
	}
	lower("org", "", h.org)
	for level, counters := range map[string]map[string]*orgBudgetCounter{"key": h.keys, "user": h.users} {
		for key, bc := range counters {
			lower(level, key, bc)
		}
	}
}
