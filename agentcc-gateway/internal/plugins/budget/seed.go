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

// OrgSpendSummary holds spend data for a single org, used to seed
// per-org hierarchy counters on gateway startup.
type OrgSpendSummary struct {
	TotalSpend float64            `json:"total_spend"`
	PerKey     map[string]float64 `json:"per_key"`
	PerUser    map[string]float64 `json:"per_user"`
	PerModel   map[string]float64 `json:"per_model"`
	PerTeam    map[string]float64 `json:"per_team"`
	PerTag     map[string]float64 `json:"per_tag"`
}

type spendSeeder interface {
	// SeedSpendAt seeds a counter that is not there yet.
	SeedSpendAt(org, level, key, period string, at time.Time, totalSpend float64, modelSpend map[string]float64) bool
	SeedSpendFloorAt(org, level, key, period string, at time.Time, totalSpend float64, modelSpend map[string]float64) bool
}

// StartupRestore joins a single spend fetch with each org's first config load.
// Config changes after the restore must not replay the startup balance.
type StartupRestore struct {
	plugin     *Plugin
	mu         sync.Mutex
	ready      map[string]bool // completed config callbacks; nil once the summary arrives
	pending    *tenant.SpendSummary
	reseedLoad func(period string) *tenant.SpendSummary
}

func (p *Plugin) NewStartupRestore() *StartupRestore {
	return &StartupRestore{plugin: p, ready: make(map[string]bool)}
}

// SetReseedLoader configures a loader used during Restore to reseed any org
// budget periods that differ from the startup summary period (for example,
// daily budgets when startup loaded a monthly summary).
func (r *StartupRestore) SetReseedLoader(load func(period string) *tenant.SpendSummary) {
	r.mu.Lock()
	r.reseedLoad = load
	r.mu.Unlock()
}

// Restore is called once, with nil if the fetch failed. The caller can still
// read its summary to seed counters that don't depend on tenant config.
func (r *StartupRestore) Restore(summary *tenant.SpendSummary) {
	r.mu.Lock()
	ready := r.ready
	r.ready = nil
	reseedLoad := r.reseedLoad
	if summary != nil && len(summary.Orgs) != 0 && r.plugin.tenantStore != nil {
		pending := *summary
		pending.Orgs = maps.Clone(summary.Orgs)
		r.pending = &pending
	}
	r.mu.Unlock()
	for orgID := range ready {
		seededPeriod := r.ConfigChangedSeededPeriod(orgID)
		if reseedLoad != nil {
			r.plugin.ReseedOrg(orgID, seededPeriod, reseedLoad)
		}
	}
}

// ConfigChanged is called after invalidating the old local counters. The two
// arrival paths claim a pending org under the same lock, then seed outside it.
func (r *StartupRestore) ConfigChanged(orgID string) {
	r.ConfigChangedSeededPeriod(orgID)
}

// ConfigChangedSeededPeriod behaves like ConfigChanged and returns the
// canonical period seeded from the startup snapshot (or "" if none was seeded).
func (r *StartupRestore) ConfigChangedSeededPeriod(orgID string) string {
	period, seed := r.claimWithPeriod(orgID)
	if seed != nil {
		seed()
		return period
	}
	return ""
}

// ConfigChangedWithRestoreState returns the startup-seeded period and whether
// Restore has already completed (so callers know whether to trigger an
// immediate mid-period reseed for other periods or wait for Restore).
func (r *StartupRestore) ConfigChangedWithRestoreState(orgID string) (string, bool) {
	period, seed, restored := r.claimWithPeriodWithRestoreState(orgID)
	if seed != nil {
		seed()
		return budgetpkg.CanonicalPeriod(period), restored
	}
	return "", restored
}

func (r *StartupRestore) claim(orgID string) func() {
	_, seed := r.claimWithPeriod(orgID)
	return seed
}

func (r *StartupRestore) claimWithPeriod(orgID string) (string, func()) {
	period, seed, _ := r.claimWithPeriodWithRestoreState(orgID)
	if seed != nil {
		return budgetpkg.CanonicalPeriod(period), seed
	}
	return "", nil
}

func (r *StartupRestore) claimWithPeriodWithRestoreState(orgID string) (string, func(), bool) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.ready != nil {
		if r.plugin.tenantStore.Get(orgID) != nil {
			r.ready[orgID] = true
		} else {
			delete(r.ready, orgID)
		}
		return "", nil, false
	}
	snapshot := r.pending
	if snapshot == nil {
		return "", nil, true
	}
	now := time.Now().UTC()
	if !snapshot.CurrentAt(now) {
		r.pending = nil // none of the remaining orgs can use this snapshot
		return "", nil, true
	}
	spend, ok := snapshot.Orgs[orgID]
	orgCfg := r.plugin.tenantStore.Get(orgID)
	if !ok || orgCfg == nil {
		return "", nil, true
	}
	delete(snapshot.Orgs, orgID)
	if len(snapshot.Orgs) == 0 {
		r.pending = nil
	}
	budgets := orgCfg.Budgets
	return snapshot.Period, func() { r.plugin.seedOrgSpend(orgID, budgets, snapshot.Period, now, spend, redisSpend{floor: &spend}) }, true
}

// OrgBudgetPeriods returns the distinct canonical periods configured on an
// org's enabled budgets, at every level. Returns nil when budgets are disabled
// or the org has no active limits.
func (p *Plugin) OrgBudgetPeriods(orgID string) []string {
	if p.tenantStore == nil || orgID == "" {
		return nil
	}
	orgCfg := p.tenantStore.Get(orgID)
	if orgCfg == nil {
		return nil
	}
	return orgBudgetPeriods(orgCfg.Budgets, false)
}

// orgBudgetPeriods lists the distinct canonical periods of an org's enabled
// budgets that have a limit, or of the blocking ones only.
func orgBudgetPeriods(budgets *tenant.BudgetsConfig, blocking bool) []string {
	if budgets == nil || !budgets.Enabled {
		return nil
	}
	var periods []string
	add := func(limit float64, action, raw string) {
		if limit <= 0 || blocking && action != tenant.BudgetActionBlock {
			return
		}
		if period := budgetpkg.CanonicalPeriod(restorePeriod(budgets, raw)); !slices.Contains(periods, period) {
			periods = append(periods, period)
		}
	}
	add(budgets.OrgLimit, budgets.OrgBudgetAction(), budgets.OrgPeriod)
	for _, levels := range []map[string]*tenant.BudgetLevelConfig{budgets.Keys, budgets.Users, budgets.Teams, budgets.Tags} {
		for _, lc := range levels {
			if lc != nil {
				add(lc.Limit, lc.LevelAction(), lc.Period)
			}
		}
	}
	return periods
}

// SeedOrgFromSummary applies a current-period spend summary as a floor on the
// org's matching in-memory and Redis budget counters. Logs in doubt count in memory
// only, where they can be taken back. While the start-up seed still has to read the
// org's spend, its counters of the default period in Redis wait for that.
func (p *Plugin) SeedOrgFromSummary(orgID string, summary *tenant.SpendSummary) bool {
	return p.seedOrgFrom(orgID, summary, false)
}

// SeedOrgAtStart is SeedOrgFromSummary for a gateway that starts: logs in doubt can be
// calls that no counter in Redis has, so they go into those there too, and stay.
func (p *Plugin) SeedOrgAtStart(orgID string, summary *tenant.SpendSummary) bool {
	return p.seedOrgFrom(orgID, summary, true)
}

func (p *Plugin) seedOrgFrom(orgID string, summary *tenant.SpendSummary, starts bool) bool {
	if summary == nil || p.tenantStore == nil || orgID == "" {
		return false
	}
	now := time.Now().UTC()
	if !summary.CurrentAt(now) {
		return false
	}
	if _, ok := summary.Orgs[orgID]; !ok {
		return false
	}
	orgCfg := p.tenantStore.Get(orgID)
	if orgCfg == nil || orgCfg.Budgets == nil || !orgCfg.Budgets.Enabled {
		return false
	}
	p.SeedDoubt(orgID, summary)
	spend, all := summary.Certain().Orgs[orgID], summary.Orgs[orgID]
	var shared redisSpend
	switch {
	case starts && p.SeedsEveryOrgIn(summary.Period):
		shared = redisSpend{unlessThere: &all, floor: &spend}
	case starts:
		shared.floor = &all
	case !p.SeedsEveryOrgIn(summary.Period) || !p.seedHeld(orgID, summary.Period):
		// A new counter of the default period waits for the start's read, which puts
		// the logs in doubt only into one that is not there.
		shared.floor = &spend
	}
	p.seedOrgSpend(orgID, orgCfg.Budgets, summary.Period, now, spend, shared)
	return true
}

// ReseedOrg refreshes an org's budget counters from current-period spend for
// every configured budget period (skipping skipPeriod when already seeded).
// Call this when an org enables budgets or changes its limit/period mid-period
// so already-recorded spend is enforced immediately. While the start-up seed
// holds budgets, it ends the hold of this org for each period it seeds.
func (p *Plugin) ReseedOrg(orgID, skipPeriod string, load func(period string) *tenant.SpendSummary) {
	if load == nil {
		return
	}
	if skipPeriod != "" {
		skipPeriod = budgetpkg.CanonicalPeriod(skipPeriod)
	}
	for _, period := range p.OrgBudgetPeriods(orgID) {
		if period == skipPeriod {
			continue
		}
		if summary := load(period); summary != nil {
			// The first read of an org's spend is that of the start, although its
			// settings came before the start-up seed got to it.
			p.seedOrgFrom(orgID, summary, p.seedHeld(orgID, period))
			// An org that has spent nothing is not in the summary: that is
			// known then too.
			if summary.CurrentAt(time.Now()) {
				p.SpendSeedRead(orgID, period)
			}
		}
	}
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

// redisSpend is what a seed puts into an org's counters in Redis, that all gateways
// share: into those that are not there yet, and as a floor.
type redisSpend struct{ unlessThere, floor *tenant.OrgSpendSummary }

// seedOrgSpend applies spend as a floor on the org's counters in memory, and shared on
// those in Redis.
func (p *Plugin) seedOrgSpend(orgID string, budgets *tenant.BudgetsConfig, summaryPeriod string, now time.Time, spend tenant.OrgSpendSummary, shared redisSpend) {
	if budgets == nil || !budgets.Enabled {
		return
	}

	hc := p.getOrgHierarchy(orgID)
	// Pin the hierarchy before checking its restore settings. A prior window
	// change skips both ledgers; a later invalidation detaches hc.
	if current := p.tenantStore.Get(orgID); current == nil || !sameRestoreBudgets(budgets, current.Budgets) {
		return
	}
	// Use the time validated by CurrentAt for both ledgers, even if the
	// window rolls over between checking the period and writing the floor.
	eachBudgetSpend(budgets, summaryPeriod, spend, func(level, key, period string, limit, total float64, models map[string]float64) {
		if limit > 0 {
			seedCounter(hc.getOrCreateCounter(level, key), period, now, total, models)
		}
	})
	if seeder, ok := p.redisBudget.(spendSeeder); ok {
		if shared.unlessThere != nil {
			eachBudgetSpend(budgets, summaryPeriod, *shared.unlessThere, func(level, key, period string, _, total float64, models map[string]float64) {
				seeder.SeedSpendAt(orgID, level, redisKeyPart(key), period, now, total, models)
			})
		}
		if shared.floor != nil {
			eachBudgetSpend(budgets, summaryPeriod, *shared.floor, func(level, key, period string, _, total float64, models map[string]float64) {
				seeder.SeedSpendFloorAt(orgID, level, redisKeyPart(key), period, now, total, models)
			})
		}
	}

	slog.Info("org spend seeded", "org_id", orgID, "total", spend.TotalSpend)
}

// eachBudgetSpend calls seed with the spend of each of the org's budgets that count
// over period.
func eachBudgetSpend(budgets *tenant.BudgetsConfig, period string, spend tenant.OrgSpendSummary, seed func(level, key, period string, limit, total float64, models map[string]float64)) {
	period = budgetpkg.CanonicalPeriod(period)
	each := func(level, key, own string, limit, total float64, models map[string]float64) {
		if own = restorePeriod(budgets, own); budgetpkg.CanonicalPeriod(own) == period {
			seed(level, key, own, limit, total, models)
		}
	}
	if budgets.OrgLimit > 0 {
		each("org", "", budgets.OrgPeriod, budgets.OrgLimit, spend.TotalSpend, spend.PerModel)
	}
	for _, l := range []struct {
		level   string
		budgets map[string]*tenant.BudgetLevelConfig
		spends  map[string]float64
	}{{"key", budgets.Keys, spend.PerKey}, {"user", budgets.Users, spend.PerUser}, {"team", budgets.Teams, spend.PerTeam}, {"tag", budgets.Tags, spend.PerTag}} {
		for key, lc := range l.budgets {
			if total, ok := l.spends[key]; lc != nil && ok {
				each(l.level, key, lc.Period, lc.Limit, total, nil)
			}
		}
	}
}

// SeedOrgSpend initialises the per-org hierarchy counters from historical
// spend data retrieved from the control plane.
//
// cmd/agentcc/main.go reads the summary for the gateway's default period
// (budgets.default_period, else monthly: seedPeriod), so a counter is seeded
// only when it counts over that period; a counter of another period is seeded
// from that period's summary (SeedOrgFromSummary). The org level is seeded for
// every org, its budgets on, off or not set, as it is counted for every org
// (recordOrgHierarchicalSpend). A seed never lowers what the gateway has
// already counted in the same period.
func (p *Plugin) SeedOrgSpend(orgID string, summary OrgSpendSummary) {
	if p.tenantStore == nil {
		return
	}
	var budgets *tenant.BudgetsConfig
	if orgCfg := p.tenantStore.Get(orgID); orgCfg != nil {
		budgets = orgCfg.Budgets
	}

	hc := p.getOrgHierarchy(orgID)
	now := p.clock()
	seeded := budgetpkg.RefusalPeriod(p.seedPeriod())
	inSeedPeriod := func(period string) bool { return budgetpkg.RefusalPeriod(period) == seeded }

	// Seed org-level counter.
	if orgPeriod := orgBudgetPeriod(budgets); inSeedPeriod(orgPeriod) {
		seedCounter(hc.getOrCreateCounter("org", ""), orgPeriod, now, summary.TotalSpend, summary.PerModel)
	}
	if budgets == nil {
		slog.Debug("org spend seeded", "org_id", orgID, "total", summary.TotalSpend)
		return
	}

	defaultPeriod := budgets.DefaultPeriod
	if defaultPeriod == "" {
		defaultPeriod = "monthly"
	}

	// Seed per-key counters.
	if budgets.Keys != nil {
		for keyName, lc := range budgets.Keys {
			if lc == nil || lc.Limit <= 0 {
				continue
			}
			spend, ok := summary.PerKey[keyName]
			if !ok {
				continue
			}
			period := lc.Period
			if period == "" {
				period = defaultPeriod
			}
			if !inSeedPeriod(period) {
				continue
			}
			bc := hc.getOrCreateCounter("key", keyName)
			seedCounter(bc, period, now, spend, nil)
		}
	}

	// Seed per-user counters.
	if budgets.Users != nil {
		for userName, lc := range budgets.Users {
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
			if !inSeedPeriod(period) {
				continue
			}
			bc := hc.getOrCreateCounter("user", userName)
			seedCounter(bc, period, now, spend, nil)
		}
	}

	// Seed per-team and per-tag counters, under the names the org's team and
	// tag budgets count by (recordOrgHierarchicalSpend).
	seedLevel := func(level string, levels map[string]*tenant.BudgetLevelConfig, spends map[string]float64) {
		for name, lc := range levels {
			if lc == nil || lc.Limit <= 0 {
				continue
			}
			spend, ok := spends[name]
			if !ok {
				continue
			}
			period := lc.Period
			if period == "" {
				period = defaultPeriod
			}
			if !inSeedPeriod(period) {
				continue
			}
			seedCounter(hc.getOrCreateCounter(level, name), period, now, spend, nil)
		}
	}
	seedLevel("team", budgets.Teams, summary.PerTeam)
	seedLevel("tag", budgets.Tags, summary.PerTag)

	if budgets.Enabled {
		slog.Info("org spend seeded", "org_id", orgID, "total", summary.TotalSpend)
	} else {
		slog.Debug("org spend seeded", "org_id", orgID, "total", summary.TotalSpend)
	}
}

// RedisLevelKey is the key an org budget level's Redis counter is stored
// under for a level key (a key name, user, team or tag): the start-up seed
// writes the counter the requests read.
func RedisLevelKey(key string) string { return redisKeyPart(key) }

// seedPeriod is the period cmd/agentcc/main.go reads the start-up spend
// summary for: the gateway's default budget period (the node tracker's,
// built from the same config), else monthly.
func (p *Plugin) seedPeriod() string {
	if p.tracker != nil {
		if period := p.tracker.DefaultPeriod(); period != "" {
			return period
		}
	}
	return "monthly"
}

// SeedsEveryOrgIn reports whether every org's spend is counted in the period, so
// that SeedOrgSpend seeds it: it is the gateway's default one.
func (p *Plugin) SeedsEveryOrgIn(period string) bool {
	return budgetpkg.CanonicalPeriod(period) == budgetpkg.CanonicalPeriod(p.seedPeriod())
}

// seedCounter sets a counter to the seed for the current period. A counter
// already in that period keeps the larger of what it counted and the seed,
// in total and per model: both count real spend, the seed from the request
// logs and the counter since the gateway started.
func seedCounter(bc *orgBudgetCounter, period string, now time.Time, totalSpend float64, modelSpend map[string]float64) {
	if bc == nil {
		return
	}
	bc.mu.Lock()
	defer bc.mu.Unlock()

	if !bc.startSeed(period, now) {
		return // a live request already advanced this counter past the snapshot
	}
	bc.doubts.Raise(&bc.totalSpend, bc.modelSpend, budgetpkg.Spend{Total: totalSpend, Models: modelSpend}, 0)
}

// startSeed makes the counter count in the period of a seed at now. It reports
// false when the counter is in a later one already. Caller must hold bc.mu.
func (bc *orgBudgetCounter) startSeed(period string, now time.Time) bool {
	start := budgetpkg.PeriodStart(period, now)
	// Compared in the seed's period: a counter that counted a shorter one, before
	// the budget's period was changed, started later without being past it.
	if budgetpkg.PeriodStart(period, bc.periodStart).After(start) {
		return false
	}
	bc.roll(period, now)
	if bc.modelSpend == nil {
		bc.modelSpend = make(map[string]float64)
	}
	bc.periodStart = start
	return true
}
