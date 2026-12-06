package budget

import (
	"log/slog"
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type spendSeeder interface {
	SeedSpend(org, level, key, period string, totalSpend float64, modelSpend map[string]float64) bool
}

// SeedOrgSpend initialises the per-org hierarchy counters from historical
// spend data retrieved from the control plane.
func (p *Plugin) SeedOrgSpend(orgID, summaryPeriod string, summary tenant.OrgSpendSummary) {
	if p.tenantStore == nil {
		return
	}
	orgCfg := p.tenantStore.Get(orgID)
	if orgCfg == nil || orgCfg.Budgets == nil || !orgCfg.Budgets.Enabled {
		return
	}

	hc := p.getOrgHierarchy(orgID)
	now := time.Now().UTC()

	defaultPeriod := orgCfg.Budgets.DefaultPeriod
	if defaultPeriod == "" {
		defaultPeriod = "monthly"
	}

	// Seed org-level counter.
	if orgCfg.Budgets.OrgLimit > 0 {
		orgPeriod := orgCfg.Budgets.OrgPeriod
		if orgPeriod == "" {
			orgPeriod = defaultPeriod
		}
		bc := hc.getOrCreateCounter("org", "")
		seedCounter(bc, orgPeriod, now, summary.TotalSpend, summary.PerModel)
	}

	// The summary covers one window. Never put its spend in a key counter
	// for a different window, whether local or shared across replicas.
	seeder, _ := p.redisBudget.(spendSeeder)
	for keyName, lc := range orgCfg.Budgets.Keys {
		spend, ok := summary.PerKey[keyName]
		if lc == nil || !ok {
			continue
		}
		period := lc.Period
		if period == "" {
			period = defaultPeriod
		}
		if period != summaryPeriod {
			continue
		}
		if lc.Limit > 0 {
			bc := hc.getOrCreateCounter("key", keyName)
			seedCounter(bc, period, now, spend, nil)
		}
		if seeder != nil {
			seeder.SeedSpend(orgID, "key", keyName, period, spend, nil)
		}
	}

	// Seed per-user counters.
	if orgCfg.Budgets.Users != nil {
		for userName, lc := range orgCfg.Budgets.Users {
			if lc == nil || lc.Limit <= 0 {
				continue
			}
			spend, ok := summary.PerUser[userName]
			if !ok {
				continue
			}
			period := lc.Period
			if period == "" {
				period = defaultPeriod
			}
			bc := hc.getOrCreateCounter("user", userName)
			seedCounter(bc, period, now, spend, nil)
		}
	}

	slog.Info("org spend seeded", "org_id", orgID, "total", summary.TotalSpend)
}

func seedCounter(bc *orgBudgetCounter, period string, now time.Time, totalSpend float64, modelSpend map[string]float64) {
	if bc == nil {
		return
	}
	bc.mu.Lock()
	defer bc.mu.Unlock()

	start := budgetpkg.PeriodStart(period, now)
	bc.periodStart = start
	bc.totalSpend = totalSpend
	bc.modelSpend = make(map[string]float64)
	for m, s := range modelSpend {
		bc.modelSpend[m] = s
	}
}
