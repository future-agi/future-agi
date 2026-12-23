package budget

import (
	"maps"
	"slices"
	"sync"
	"sync/atomic"
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// seedHold is what the start-up spend seed holds: every blocking budget level
// whose recorded spend is not read yet. The spend is read per period, for all
// orgs at once or for one org. A nil seedHold holds nothing, a new one
// everything; it only ever gets smaller.
type seedHold struct {
	read sync.Map // orgPeriod -> struct{}
	any  atomic.Bool
}

// orgPeriod is one org's spend in a period, or with no org that of all orgs.
type orgPeriod struct{ orgID, period string }

// unread reports whether an org's spend in the period is still to be read. With
// no org it is about the node's own budgets, which count all orgs.
func (h *seedHold) unread(orgID, period string) bool {
	if h == nil {
		return false
	}
	period = budgetpkg.CanonicalPeriod(period)
	if _, ok := h.read.Load(orgPeriod{"", period}); ok {
		return false
	}
	return orgID == "" || !h.ownRead(orgID, period)
}

// ownRead reports whether the org's spend was read on its own.
func (h *seedHold) ownRead(orgID, period string) bool {
	if h == nil {
		return false
	}
	_, ok := h.read.Load(orgPeriod{orgID, budgetpkg.CanonicalPeriod(period)})
	return ok
}

// RequireSpendSeed makes every blocking org budget level, and every blocking
// level of the node's own budgets, fail closed with 503
// budget_state_unavailable until SpendSeedRead names it or MarkSpendSeeded:
// before the start-up seed has read what each org spent this period, a counter
// would start from zero and an exhausted budget would admit again. Calls held
// to no budget level are not affected. cmd/agentcc calls it before serving
// when it seeds. A second call changes nothing until MarkSpendSeeded.
func (p *Plugin) RequireSpendSeed() {
	if p.seedHold.CompareAndSwap(nil, &seedHold{}) {
		p.seedStatus.observe(true, time.Now())
	}
}

// SpendSeedRead lifts RequireSpendSeed's hold on the budgets that count over
// the period, once its spend is seeded: those of one org, or with no org those
// of every org and the node's own. The others stay held.
func (p *Plugin) SpendSeedRead(orgID, period string) {
	h := p.seedHold.Load()
	if h == nil {
		return
	}
	period = budgetpkg.CanonicalPeriod(period)
	h.read.Store(orgPeriod{orgID, period}, struct{}{})
	if orgID == "" {
		h.any.Store(true)
		p.seedStatus.over(period)
	}
}

// SpendSeeding reports whether the start-up spend seed still has periods to
// read or to look for.
func (p *Plugin) SpendSeeding() bool { return p.seedHold.Load() != nil }

// MarkSpendSeeded lifts RequireSpendSeed's hold once the seed has succeeded.
func (p *Plugin) MarkSpendSeeded() {
	p.seedHold.Store(nil)
	p.seedStatus.observe(false, time.Now())
}

// UnreadSeedPeriods lists the periods whose spend of all orgs the seed still
// has to read: the default one, which counts for every org, and those of the
// node's budgets and of each org's whose spend was not read on its own.
func (p *Plugin) UnreadSeedPeriods() []string {
	h := p.seedHold.Load()
	unread := map[string]bool{}
	if h.unread("", p.seedPeriod()) {
		unread[budgetpkg.CanonicalPeriod(p.seedPeriod())] = true
	}
	if h != nil && p.tracker != nil {
		for _, period := range p.tracker.OtherSeedPeriods() {
			if h.unread("", period) {
				unread[period] = true
			}
		}
	}
	p.eachUnread(h, func(orgCfg *tenant.OrgConfig) []string { return orgBudgetPeriods(orgCfg.Budgets, false) }, unread)
	return slices.Sorted(maps.Keys(unread))
}

// heldSeedPeriods lists the unread periods that a blocking budget counts over.
func (p *Plugin) heldSeedPeriods(h *seedHold) []string {
	held := map[string]bool{}
	if h != nil && p.enabled && p.tracker != nil {
		for _, period := range p.tracker.BlockingPeriods() {
			if h.unread("", period) {
				held[period] = true
			}
		}
	}
	p.eachUnread(h, func(orgCfg *tenant.OrgConfig) []string {
		if orgCfg.BudgetsFailMode() == "open" {
			return nil
		}
		return orgBudgetPeriods(orgCfg.Budgets, true)
	}, held)
	return slices.Sorted(maps.Keys(held))
}

// eachUnread adds to unread the periods of each org that are not read for it.
func (p *Plugin) eachUnread(h *seedHold, periodsOf func(*tenant.OrgConfig) []string, unread map[string]bool) {
	if h == nil || p.tenantStore == nil {
		return
	}
	for orgID, orgCfg := range p.tenantStore.GetAll() {
		if orgCfg == nil {
			continue
		}
		for _, period := range periodsOf(orgCfg) {
			if h.unread(orgID, period) {
				unread[period] = true
			}
		}
	}
}
