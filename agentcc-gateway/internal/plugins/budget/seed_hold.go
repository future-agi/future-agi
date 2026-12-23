package budget

import (
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
)

// seedHold is what the start-up spend seed holds: every blocking budget level
// that counts over a period not in read. nil holds nothing, the zero value
// every period.
type seedHold struct {
	read map[string]bool
	// left names the periods that a budget is known to use and that are still
	// to be read, for the hold's status.
	left []string
}

func (h *seedHold) unread(period string) bool {
	return h != nil && !h.read[budgetpkg.CanonicalPeriod(period)]
}

// active reports whether h holds a level that a call can meet.
func (h *seedHold) active() bool {
	return h != nil && (len(h.read) == 0 || len(h.left) > 0)
}

// RequireSpendSeed makes every blocking org budget level, and every blocking
// level of the node's own budgets, fail closed with 503
// budget_state_unavailable until SpendSeedRead names its period or
// MarkSpendSeeded: before the start-up seed has read what each org spent this
// period, a counter would start from zero and an exhausted budget would admit
// again. Calls held to no budget level are not affected. cmd/agentcc calls it
// before serving when it seeds.
func (p *Plugin) RequireSpendSeed() {
	p.seedStatus.held(time.Now())
	p.seedHold.Store(&seedHold{})
}

// SpendSeedRead lifts RequireSpendSeed's hold on the levels that count over
// one of the periods in read. The others stay held; left names those that a
// budget is known to use, and while there are any the hold is reported
// (SpendSeedHold).
func (p *Plugin) SpendSeedRead(read, left []string) {
	hold := &seedHold{read: make(map[string]bool, len(read)), left: left}
	for _, period := range read {
		hold.read[budgetpkg.CanonicalPeriod(period)] = true
	}
	p.seedHold.Store(hold)
	if hold.active() {
		p.seedStatus.retry(time.Now())
	} else {
		p.seedStatus.lifted()
	}
}

// SpendSeeding reports whether the start-up spend seed still has periods to
// read or to look for.
func (p *Plugin) SpendSeeding() bool { return p.seedHold.Load() != nil }

// MarkSpendSeeded lifts RequireSpendSeed's hold once the seed has succeeded.
func (p *Plugin) MarkSpendSeeded() {
	p.seedHold.Store(nil)
	p.seedStatus.lifted()
}
