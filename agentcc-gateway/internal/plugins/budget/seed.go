package budget

import (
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
	plugin      *Plugin
	mu          sync.Mutex
	ready       map[string]bool // completed config callbacks; nil once the summary arrives
	pending     *tenant.SpendSummary
	configFirst map[string]bool // pending orgs present in the store when Restore accepted the summary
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
		// MergeBulk publishes configs before notifying us. Take one store
		// snapshot to decide which orgs may restore local org/user spend;
		// the callback determines when it is safe to seed, not what to seed.
		configs := r.plugin.tenantStore.GetAll()
		r.configFirst = make(map[string]bool)
		for orgID := range summary.Orgs {
			if configs[orgID] != nil {
				r.configFirst[orgID] = true
			}
		}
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
	r.mu.Lock()
	if r.ready != nil {
		if r.plugin.tenantStore.Get(orgID) != nil {
			r.ready[orgID] = true
		} else {
			delete(r.ready, orgID)
		}
		r.mu.Unlock()
		return
	}
	snapshot := r.pending
	if snapshot == nil {
		r.mu.Unlock()
		return
	}
	now := time.Now().UTC()
	if !snapshot.CurrentAt(now) {
		r.pending = nil // none of the remaining orgs can use this snapshot
		r.configFirst = nil
		r.mu.Unlock()
		return
	}
	spend, ok := snapshot.Orgs[orgID]
	orgCfg := r.plugin.tenantStore.Get(orgID)
	if !ok || orgCfg == nil {
		r.mu.Unlock()
		return
	}
	configFirst := r.configFirst[orgID]
	delete(r.configFirst, orgID)
	delete(snapshot.Orgs, orgID)
	if len(snapshot.Orgs) == 0 {
		r.pending = nil
		r.configFirst = nil
	}
	r.mu.Unlock()
	r.plugin.seedOrgSpend(orgID, orgCfg, snapshot.Period, now, spend, configFirst)
}

func (p *Plugin) seedOrgSpend(orgID string, orgCfg *tenant.OrgConfig, summaryPeriod string, now time.Time, summary tenant.OrgSpendSummary, configFirst bool) {
	if orgCfg.Budgets == nil || !orgCfg.Budgets.Enabled {
		return
	}

	hc := p.getOrgHierarchy(orgID)

	defaultPeriod := orgCfg.Budgets.DefaultPeriod
	if defaultPeriod == "" {
		defaultPeriod = "monthly"
	}

	// Only named keys support deferred replay. Keep the local org and user
	// restores on their original path, when config preceded the summary.
	if configFirst && orgCfg.Budgets.OrgLimit > 0 {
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
			seeder.SeedSpendFloorAt(orgID, "key", keyName, period, now, spend, nil)
		}
	}

	// Seed per-user counters.
	if configFirst {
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
	if bc.periodStart.After(start) {
		return // a live request already advanced this counter past the snapshot
	}
	bc.periodStart = start
	bc.totalSpend = totalSpend
	bc.modelSpend = make(map[string]float64)
	for m, s := range modelSpend {
		bc.modelSpend[m] = s
	}
}
