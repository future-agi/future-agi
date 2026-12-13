package budget

import (
	"cmp"
	"context"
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
	active  int // claimed orgs whose initial writes have not returned
	failed  []func() bool
	changed chan struct{}
}

func (p *Plugin) NewStartupRestore() *StartupRestore {
	return &StartupRestore{plugin: p, ready: make(map[string]bool), changed: make(chan struct{}, 1)}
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
		r.notify()
		return nil
	}
	spend, ok := snapshot.Orgs[orgID]
	orgCfg := r.plugin.tenantStore.Get(orgID)
	if !ok {
		return nil
	}
	if orgCfg == nil {
		r.notify() // this org no longer has a configured floor
		return nil
	}
	delete(snapshot.Orgs, orgID)
	if len(snapshot.Orgs) == 0 {
		r.pending = nil
	}
	budgets := orgCfg.Budgets
	r.active++
	return func() {
		failed := r.plugin.seedOrgSpend(orgID, budgets, snapshot.Period, now, spend)
		r.mu.Lock()
		r.active--
		r.failed = append(r.failed, failed...)
		r.mu.Unlock()
		r.notify()
	}
}

func (r *StartupRestore) notify() {
	select {
	case r.changed <- struct{}{}:
	default:
	}
}

// RunSharedFloors waits for local and shared floors and retries failed shared writes.
// After config sync, an org without a config has no configured floor to wait for.
// Its first config callback can still supply work later in the snapshot window.
func (r *StartupRestore) RunSharedFloors(ctx context.Context, snapshots, configs <-chan struct{}, complete func()) {
	delay := 2 * time.Second
	var failed []func() bool
	for ctx.Err() == nil {
		r.mu.Lock()
		failed = append(failed, r.failed...)
		r.failed = nil
		idle := r.active == 0 && len(failed) == 0
		finished := idle && r.pending == nil
		ready := complete != nil && snapshots == nil && idle && !r.awaitingConfig(configs == nil)
		r.mu.Unlock()
		if ready {
			complete()
			complete = nil
		}
		if snapshots == nil && finished {
			return
		}
		if len(failed) != 0 {
			select {
			case <-ctx.Done():
				return
			case <-time.After(delay):
			}
			remaining := failed[:0]
			for _, write := range failed {
				if ctx.Err() != nil {
					return
				}
				if !write() {
					remaining = append(remaining, write)
				}
			}
			clear(failed[len(remaining):])
			failed = remaining
			delay = min(2*delay, 30*time.Second)
			continue
		}
		delay = 2 * time.Second
		select {
		case <-ctx.Done():
			return
		case <-r.changed:
		case <-snapshots:
			snapshots = nil
		case <-configs:
			configs = nil
		}
	}
}

// awaitingConfig is called under r.mu. A published config can still have its
// invalidation and floor callback in flight on the other sync worker.
func (r *StartupRestore) awaitingConfig(configsLoaded bool) bool {
	if r.pending == nil {
		return false
	}
	if !configsLoaded {
		return true
	}
	for id := range r.pending.Orgs {
		if r.plugin.tenantStore.Get(id) != nil {
			return true
		}
	}
	return false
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

func (p *Plugin) seedOrgSpend(orgID string, budgets *tenant.BudgetsConfig, summaryPeriod string, now time.Time, summary tenant.OrgSpendSummary) []func() bool {
	if budgets == nil || !budgets.Enabled {
		return nil
	}

	hc := p.getOrgHierarchy(orgID)
	// Pin the hierarchy before checking its restore settings. A prior window
	// change skips both ledgers; a later invalidation detaches hc.
	if current := p.tenantStore.Get(orgID); current == nil || !sameRestoreBudgets(budgets, current.Budgets) {
		return nil
	}
	var failed []func() bool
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
		if seeder != nil && !seeder.SeedSpendFloorAt(orgID, level, key, period, now, spend, models) {
			start := budgetpkg.PeriodStart(period, now)
			failed = append(failed, func() bool {
				if !budgetpkg.PeriodStart(period, time.Now().UTC()).Equal(start) {
					return true
				}
				cfg := p.tenantStore.Get(orgID)
				if cfg == nil || !hasRestoreScope(cfg.Budgets, level, key, period) {
					return true
				}
				return seeder.SeedSpendFloorAt(orgID, level, key, period, now, spend, models)
			})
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

	if len(failed) != 0 {
		slog.Info("org spend floors pending", "org_id", orgID, "floors", len(failed))
	} else {
		slog.Info("org spend seeded", "org_id", orgID, "total", summary.TotalSpend)
	}
	return failed
}

func hasRestoreScope(b *tenant.BudgetsConfig, level, key, period string) bool {
	if b == nil || !b.Enabled {
		return false
	}
	switch level {
	case "org":
		return b.OrgLimit > 0 && restorePeriod(b, b.OrgPeriod) == period
	case "key":
		return b.Keys[key] != nil && restorePeriod(b, b.Keys[key].Period) == period
	case "user":
		return b.Users[key] != nil && restorePeriod(b, b.Users[key].Period) == period
	default:
		return false
	}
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
