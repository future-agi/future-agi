package budget

import (
	"maps"
	"slices"
	"sync"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
)

// NoteSpend notes every counter in this gateway's memory, by org. Those of the
// node's own budgets are under "". Until done is called, later reports the
// requests that were counted after that. It can miss one that was being counted
// at that moment, and never names one that a note has.
func (p *Plugin) NoteSpend() (notes map[string][]budgetpkg.SpendNote, later func(requestID string) bool, done func()) {
	notes = p.noteCounters()
	var ids sync.Map
	p.later.Store(&ids)
	return notes, func(id string) bool { _, ok := ids.Load(id); return ok }, func() { p.later.CompareAndSwap(&ids, nil) }
}

func (p *Plugin) noteCounters() map[string][]budgetpkg.SpendNote {
	notes := map[string][]budgetpkg.SpendNote{}
	if p.tracker != nil {
		notes[""] = p.tracker.NoteSpend()
	}
	p.orgCounters.Range(func(org, v any) bool {
		h, orgID := v.(*orgHierarchyCounters), org.(string)
		h.mu.Lock()
		defer h.mu.Unlock()
		note := func(level, key string, c *orgBudgetCounter) {
			if c != nil {
				notes[orgID] = append(notes[orgID], budgetpkg.NewSpendNote(level, key, &c.mu, &c.periodStart, &c.totalSpend, &c.modelSpend))
			}
		}
		note("org", "", h.org)
		for level, counters := range map[string]map[string]*orgBudgetCounter{"team": h.teams, "user": h.users, "key": h.keys, "tag": h.tags} {
			for key, c := range counters {
				note(level, key, c)
			}
		}
		return true
	})
	return notes
}

// CountedPeriods lists the periods that spend is counted over: the default one,
// and those of the node's budgets and of each org's.
func (p *Plugin) CountedPeriods() []string {
	periods := map[string]bool{budgetpkg.CanonicalPeriod(p.seedPeriod()): true}
	if p.tracker != nil {
		for _, period := range p.tracker.OtherSeedPeriods() {
			periods[period] = true
		}
	}
	if p.tenantStore != nil {
		for orgID := range p.tenantStore.GetAll() {
			for _, period := range p.OrgBudgetPeriods(orgID) {
				periods[period] = true
			}
		}
	}
	return slices.Sorted(maps.Keys(periods))
}
