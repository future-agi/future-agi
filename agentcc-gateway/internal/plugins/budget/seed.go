package budget

import (
	"cmp"
	"log/slog"
	"maps"
	"sync"
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type spendSeeder interface {
	SeedSpendFloorAt(org, level, key, period string, at time.Time, totalSpend float64, modelSpend map[string]float64) bool
}

// StartupRestore joins a single spend fetch with each org's first config load.
// Config changes after the restore must not replay the startup balance.
type StartupRestore struct {
	plugin  *Plugin
	mu      sync.Mutex
	ready   map[string]bool // completed config callbacks; nil once the summary arrives
	pending *tenant.SpendSummary
}

func (p *Plugin) NewStartupRestore() *StartupRestore {
	return &StartupRestore{plugin: p, ready: make(map[string]bool)}
}

// Restore is called once, with nil if the fetch failed. The caller can still
// read its summary to seed counters that don't depend on tenant config.
func (r *StartupRestore) Restore(summary *tenant.SpendSummary) {
	r.mu.Lock()
	ready := r.ready
	r.ready = nil
	if summary != nil && len(summary.Orgs) != 0 && r.plugin.tenantStore != nil {
		pending := *summary
		pending.Orgs = maps.Clone(summary.Orgs)
		r.pending = &pending
	}
	r.mu.Unlock()
	for orgID := range ready {
		r.ConfigChanged(orgID)
	}
}

// ConfigChanged is called after invalidating the old local counters. The two
// arrival paths claim a pending org under the same lock, then seed outside it.
func (r *StartupRestore) ConfigChanged(orgID string) {
	if seed := r.claim(orgID); seed != nil {
		seed()
	}
}

func (r *StartupRestore) claim(orgID string) func() {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.ready != nil {
		if r.plugin.tenantStore.Get(orgID) != nil {
			r.ready[orgID] = true
		} else {
			delete(r.ready, orgID)
		}
		return nil
	}
	snapshot := r.pending
	if snapshot == nil {
		return nil
	}
	now := time.Now().UTC()
	if !snapshot.CurrentAt(now) {
		r.pending = nil // none of the remaining orgs can use this snapshot
		return nil
	}
	spend, ok := snapshot.Orgs[orgID]
	orgCfg := r.plugin.tenantStore.Get(orgID)
	if !ok || orgCfg == nil {
		return nil
	}
	delete(snapshot.Orgs, orgID)
	if len(snapshot.Orgs) == 0 {
		r.pending = nil
	}
	budgets := orgCfg.Budgets
	return func() { r.plugin.seedOrgSpend(orgID, budgets, snapshot.Period, now, spend) }
}

func restorePeriod(budgets *tenant.BudgetsConfig, period string) string {
	return cmp.Or(period, budgets.DefaultPeriod, "monthly")
}

// sameRestoreBudgets compares the scopes, limits and windows used to seed the
// ledgers. Tenant sync can publish a fresh copy without invalidating counters.
func sameRestoreBudgets(a, b *tenant.BudgetsConfig) bool {
	if a == b {
		return true
	}
	if a == nil || b == nil || a.Enabled != b.Enabled || a.OrgLimit != b.OrgLimit ||
		restorePeriod(a, a.OrgPeriod) != restorePeriod(b, b.OrgPeriod) {
		return false
	}
	sameLevel := func(x, y *tenant.BudgetLevelConfig) bool {
		if x == nil || y == nil {
			return x == y
		}
		return x.Limit == y.Limit && restorePeriod(a, x.Period) == restorePeriod(b, y.Period)
	}
	return maps.EqualFunc(a.Users, b.Users, sameLevel) && maps.EqualFunc(a.Keys, b.Keys, sameLevel)
}

func (p *Plugin) seedOrgSpend(orgID string, budgets *tenant.BudgetsConfig, summaryPeriod string, now time.Time, summary tenant.OrgSpendSummary) {
	if budgets == nil || !budgets.Enabled {
		return
	}

	hc := p.getOrgHierarchy(orgID)
	// Pin the hierarchy before checking its restore settings. A prior window
	// change skips both ledgers; a later invalidation detaches hc.
	if current := p.tenantStore.Get(orgID); current == nil || !sameRestoreBudgets(budgets, current.Budgets) {
		return
	}
	seeder, _ := p.redisBudget.(spendSeeder)
	// Use the time validated by CurrentAt for both ledgers, even if the
	// window rolls over between checking the period and writing the floor.
	seed := func(level, key, period string, limit, spend float64, models map[string]float64) {
		period = restorePeriod(budgets, period)
		if period != summaryPeriod {
			return
		}
		if limit > 0 {
			seedCounter(hc.getOrCreateCounter(level, key), period, now, spend, models)
		}
		if seeder != nil {
			seeder.SeedSpendFloorAt(orgID, level, key, period, now, spend, models)
		}
	}

	if budgets.OrgLimit > 0 {
		seed("org", "", budgets.OrgPeriod, budgets.OrgLimit, summary.TotalSpend, summary.PerModel)
	}
	for key, lc := range budgets.Keys {
		if spend, ok := summary.PerKey[key]; lc != nil && ok {
			seed("key", key, lc.Period, lc.Limit, spend, nil)
		}
	}
	for user, lc := range budgets.Users {
		if spend, ok := summary.PerUser[user]; lc != nil && ok {
			seed("user", user, lc.Period, lc.Limit, spend, nil)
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
	if bc.periodStart.After(start) {
		return // a live request already advanced this counter past the snapshot
	}
	if bc.periodStart.Before(start) {
		bc.periodStart = start
		bc.totalSpend = 0
		clear(bc.modelSpend)
	}
	bc.totalSpend = max(bc.totalSpend, totalSpend)
	for m, s := range modelSpend {
		bc.modelSpend[m] = max(bc.modelSpend[m], s)
	}
}
