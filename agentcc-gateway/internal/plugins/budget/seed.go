package budget

import (
	"cmp"
	"log/slog"
	"maps"
	"slices"
	"sync"
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type spendSeeder interface {
	SeedSpendFloorAt(org, level, key, period string, at time.Time, totalSpend float64, modelSpend map[string]float64) bool
}

type periodRestore struct {
	arrived bool                 // true once RestorePeriod has been called for this period
	ready   map[string]bool      // completed first config callbacks waiting for this period; nil once arrived
	pending *tenant.SpendSummary // remaining orgs from this period's summary; nil before arrival or once drained/expired
}

// StartupRestore joins per-period startup spend fetches with each org's first
// config load. Config changes after an org's first load must not replay a
// startup balance.
type StartupRestore struct {
	plugin       *Plugin
	mu           sync.Mutex
	periods      map[string]*periodRestore // keyed by canonical period
	seen         map[string]bool           // orgs whose first config callback has been observed
	requested    map[string]bool           // canonical periods already fetched or scheduled
	onNeedPeriod func(period string)       // optional async trigger invoked once per newly needed period
	closed       bool                      // set by Restore(nil) to release waiting orgs
}

func (p *Plugin) NewStartupRestore() *StartupRestore {
	return &StartupRestore{
		plugin:    p,
		periods:   make(map[string]*periodRestore),
		seen:      make(map[string]bool),
		requested: make(map[string]bool),
	}
}

// SetPeriodLoader registers a callback invoked once (outside the lock) for each
// distinct canonical period configured on a tenant org that is not in
// preRequested and has not already been restored.
func (r *StartupRestore) SetPeriodLoader(load func(period string), preRequested ...string) {
	var toFetch []string
	r.mu.Lock()
	r.onNeedPeriod = load
	for _, p := range preRequested {
		r.requested[budgetpkg.CanonicalPeriod(p)] = true
	}
	if load != nil && !r.closed {
		for period, slot := range r.periods {
			if !slot.arrived && len(slot.ready) > 0 && !r.requested[period] {
				r.requested[period] = true
				toFetch = append(toFetch, period)
			}
		}
		slices.Sort(toFetch)
	}
	r.mu.Unlock()
	for _, period := range toFetch {
		load(period)
	}
}

// Restore delivers a startup spend summary for summary.Period, or releases all
// waiting orgs when summary is nil.
func (r *StartupRestore) Restore(summary *tenant.SpendSummary) {
	if summary == nil {
		r.mu.Lock()
		r.closed = true
		for _, slot := range r.periods {
			slot.arrived = true
			slot.ready = nil
		}
		r.mu.Unlock()
		return
	}
	switch summary.Period {
	case "daily", "weekly", "monthly", "total":
		r.RestorePeriod(summary.Period, summary)
	}
}

// RestorePeriod delivers the startup spend summary for one canonical period
// (or nil if the fetch for that period failed). Duplicate calls for the same
// period are ignored.
func (r *StartupRestore) RestorePeriod(period string, summary *tenant.SpendSummary) {
	period = budgetpkg.CanonicalPeriod(period)
	r.mu.Lock()
	r.requested[period] = true
	slot := r.periods[period]
	if slot != nil && slot.arrived {
		r.mu.Unlock()
		return
	}
	if slot == nil {
		slot = &periodRestore{}
		r.periods[period] = slot
	}
	slot.arrived = true
	ready := slot.ready
	slot.ready = nil
	if summary != nil && summary.Period == period && len(summary.Orgs) != 0 && r.plugin.tenantStore != nil {
		pending := *summary
		pending.Orgs = maps.Clone(summary.Orgs)
		slot.pending = &pending
	}
	r.mu.Unlock()
	for orgID := range ready {
		if seed := r.claimPeriod(period, orgID); seed != nil {
			seed()
		}
	}
}

// ConfigChanged is called after invalidating the old local counters. The two
// arrival paths claim pending period snapshots under the same lock, then seed
// and trigger any newly needed period fetches outside it.
func (r *StartupRestore) ConfigChanged(orgID string) {
	seed, toFetch := r.onConfigChanged(orgID)
	if seed != nil {
		seed()
	}
	if len(toFetch) != 0 {
		r.mu.Lock()
		load := r.onNeedPeriod
		r.mu.Unlock()
		if load != nil {
			for _, period := range toFetch {
				load(period)
			}
		}
	}
}

func (r *StartupRestore) claim(orgID string) func() {
	seed, _ := r.onConfigChanged(orgID)
	return seed
}

func (r *StartupRestore) onConfigChanged(orgID string) (func(), []string) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.plugin.tenantStore == nil {
		return nil, nil
	}
	orgCfg := r.plugin.tenantStore.Get(orgID)
	if orgCfg == nil {
		for _, slot := range r.periods {
			delete(slot.ready, orgID)
			if slot.pending != nil {
				delete(slot.pending.Orgs, orgID)
				if len(slot.pending.Orgs) == 0 {
					slot.pending = nil
				}
			}
		}
		return nil, nil
	}
	if r.seen[orgID] {
		return nil, nil
	}
	r.seen[orgID] = true

	budgets := orgCfg.Budgets
	needed := configuredPeriods(budgets)
	now := time.Now().UTC()

	var seeds []func()
	var toFetch []string
	neededSet := make(map[string]bool, len(needed))
	for _, period := range needed {
		neededSet[period] = true
		slot := r.periods[period]
		if slot == nil || !slot.arrived {
			if !r.closed {
				if slot == nil {
					slot = &periodRestore{ready: make(map[string]bool)}
					r.periods[period] = slot
				}
				slot.ready[orgID] = true
				if r.onNeedPeriod != nil && !r.requested[period] {
					r.requested[period] = true
					toFetch = append(toFetch, period)
				}
			}
			continue
		}
		if seed := r.claimFromSlotLocked(slot, orgID, budgets, now); seed != nil {
			seeds = append(seeds, seed)
		}
	}

	// Discard this org's entries from any arrived snapshots it does not need so
	// unconsumed map entries do not linger in memory.
	for period, slot := range r.periods {
		if neededSet[period] || slot.pending == nil {
			continue
		}
		delete(slot.pending.Orgs, orgID)
		if len(slot.pending.Orgs) == 0 {
			slot.pending = nil
		}
	}

	if len(seeds) == 0 {
		return nil, toFetch
	}
	if len(seeds) == 1 {
		return seeds[0], toFetch
	}
	return func() {
		for _, seed := range seeds {
			seed()
		}
	}, toFetch
}

func (r *StartupRestore) claimPeriod(period, orgID string) func() {
	r.mu.Lock()
	defer r.mu.Unlock()
	slot := r.periods[period]
	if slot == nil || !slot.arrived || slot.pending == nil || r.plugin.tenantStore == nil {
		return nil
	}
	orgCfg := r.plugin.tenantStore.Get(orgID)
	if orgCfg == nil {
		return nil
	}
	return r.claimFromSlotLocked(slot, orgID, orgCfg.Budgets, time.Now().UTC())
}

func (r *StartupRestore) claimFromSlotLocked(slot *periodRestore, orgID string, budgets *tenant.BudgetsConfig, now time.Time) func() {
	snapshot := slot.pending
	if snapshot == nil {
		return nil
	}
	if !snapshot.CurrentAt(now) {
		slot.pending = nil // none of the remaining orgs can use this snapshot
		return nil
	}
	spend, ok := snapshot.Orgs[orgID]
	if !ok {
		return nil
	}
	delete(snapshot.Orgs, orgID)
	if len(snapshot.Orgs) == 0 {
		slot.pending = nil
	}
	period := snapshot.Period
	return func() { r.plugin.seedOrgSpend(orgID, budgets, period, now, spend) }
}

func restorePeriod(budgets *tenant.BudgetsConfig, period string) string {
	return budgetpkg.CanonicalPeriod(cmp.Or(period, budgets.DefaultPeriod, "monthly"))
}

// configuredPeriods returns the sorted distinct canonical periods configured
// across an org's enabled org, key, and user budget scopes.
func configuredPeriods(budgets *tenant.BudgetsConfig) []string {
	if budgets == nil || !budgets.Enabled {
		return nil
	}
	var periods []string
	add := func(raw string) {
		p := restorePeriod(budgets, raw)
		if !slices.Contains(periods, p) {
			periods = append(periods, p)
		}
	}
	if budgets.OrgLimit > 0 {
		add(budgets.OrgPeriod)
	}
	for _, lc := range budgets.Keys {
		if lc != nil {
			add(lc.Period)
		}
	}
	for _, lc := range budgets.Users {
		if lc != nil {
			add(lc.Period)
		}
	}
	slices.Sort(periods)
	return periods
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

	slog.Info("org spend seeded", "org_id", orgID, "period", summaryPeriod, "total", summary.TotalSpend)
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
